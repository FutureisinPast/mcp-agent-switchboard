"""Encrypted, explicitly allowlisted Agent Switchboard setup transfers."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import stat
import struct
import subprocess
import sys
import tempfile
import warnings
from contextlib import ExitStack

from atomic_io import FileLock, _replace_with_retry
from broker_layout import broker_home
from hierarchy_install import BLOCK_END, BLOCK_START_RE, HierarchyPaths, _block_checksum_valid
from owner_rules import RULEBOOK, replay as replay_owner_rules, write_lock as rulebook_write_lock
from project_atlas_registry import registry_path
from project_notes import PROJECT_ID_REGEX


class SetupError(ValueError):
    pass


MAGIC = b"ASBSETUP\x00\x01"
KDF = (2**17, 8, 1)
HEADER = struct.Struct(">10sIII16s12s")
MAX_BYTES = 64 * 1024 * 1024
BUNDLE_NAME = "agent-setup.bundle"
HOST_FILES = {
    "rules/CLAUDE.md": "claude_md",
    "rules/AGENTS.md": "codex_agents_md",
    "rules/GEMINI.md": "gemini_md",
}
REGISTRY = "code-graph/projects.json"
SETTINGS = "setup-settings.json"
PROJECT_FILES = ("map_config.json", "brief.json", "notes.jsonl")
SETTINGS_PATTERNS = {
    "AGENT_BROKER_FABLE_MODE": r"(?:on_request|on request|request|default|always|off|none)",
    "AGENT_BROKER_DECISION_EVALUATOR_MODEL": r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}",
    "AGENT_BROKER_UNAVAILABLE_RECHECK_MINUTES": r"\d{1,6}(?:\.\d{1,3})?",
    "AGENT_BROKER_QUOTA_LATCH_MINUTES": r"\d{1,6}(?:\.\d{1,3})?",
    "AGENT_BROKER_CONTEXT_BUDGET": r"\d{1,7}",
    "AGENT_BROKER_WORK_MEMORY_LIMIT": r"\d{1,6}",
    "AGENT_BROKER_WORK_MEMORY_BUDGET_CHARS": r"\d{1,7}",
}
SECRET_NAME = (
    r"(?:[a-z][a-z0-9_-]*[_-])?"
    r"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|private[_-]?key|password|passwd|secret[_-]?key|token|secret)"
)
SECRET_TEXT = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|\bauthorization\s*:\s*(?:bearer|basic)\s+[a-z0-9._~+/\-=]+"
    r"|\bbearer\s+[a-z0-9._~+/\-=]{8,}"
    r"|\b(?:sk-(?:ant-|proj-|svcacct-)?[a-z0-9_-]{16,}|"
    r"gh[pousr]_[a-z0-9_]{16,}|github_pat_[a-z0-9_]{16,}|"
    r"xox[baprs]-[a-z0-9-]{10,}|(?:AKIA|ASIA)[a-z0-9]{16}|"
    r"AIza[a-z0-9_-]{30,}|ya29\.[a-z0-9_-]{12,}|"
    r"(?:glpat-|npm_|hf_|sk_live_|xai-)[a-z0-9_-]{16,}|"
    r"eyJ[a-z0-9_-]{5,}\.[a-z0-9_-]+\.[a-z0-9_-]+)"
    r"|(?<![\w-])" + SECRET_NAME + r"""["']?\s*[:=]\s*["']?[^\s"'\x60,}\]#]"""
    r"|(?-i:^\s*(?:export\s+|\$env:)?[A-Z_][A-Z0-9_]+\s*=\s*\S)"
    r"|[a-z][a-z0-9+.-]*://[^/\s@]+:[^/\s@]+@",
    re.IGNORECASE,
)
SECRET_KEY = re.compile(SECRET_NAME, re.IGNORECASE)
JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')
JSON_VALUE = re.compile(r'\s*:\s*(?!null\b|"")[^\s]')
PROSE_PATH = re.compile(
    r"""(?<![\w:/\\])(?:[a-zA-Z]:[\\/]|\\\\[^\\/\s]+[\\/]|/(?![/\s]))[^\s<>"'|]+"""
)
PATH_KEYS = frozenset({
    "root", "out_dir", "path", "paths", "repo", "cwd", "start_here", "state_db",
    "quarantine_dir", "worktree", "entrypoints", "tests", "root_prefixes",
    "path_globs", "exclude", "exclude_globs", "handoff_globs",
})
INDEX_ENTRY = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+.*?\]\((?:<([^>]+)>|([^)\s]+))")
REMOTE_URL = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"([a-z0-9][a-z0-9-]*/[a-z0-9_.-]+?)(?:\.git)?/?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Locations:
    home: Path
    broker: Path
    registry: Path
    checkout: Path

    @classmethod
    def current(cls) -> Locations:
        return cls(Path.home(), broker_home().absolute(), registry_path().absolute(),
                   Path(__file__).resolve().parent)

    @property
    def cache(self) -> Path:
        return self.broker / "setup-sync" / BUNDLE_NAME

    @property
    def claude_projects(self) -> Path:
        return HierarchyPaths(self.home, self.broker).claude_md.parent / "projects"


@dataclass(frozen=True)
class FileData:
    content: str
    mtime: int


def _native(path: Path) -> Path:
    # Use extended Windows paths for filesystem calls only. The original path
    # remains the one displayed, validated, and stored in the bundle.
    value = str(path)
    if os.name != "nt" or len(value) < 240:
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def _checked_path(path: Path) -> os.stat_result | None:
    """Check lexical ancestors before following a path, including Windows junctions."""
    if not path.is_absolute() or ".." in path.parts:
        raise SetupError(f"Expected a safe absolute path: {path}")
    if os.name == "nt" and (
        path.anchor.startswith(("\\\\?\\", "\\\\.\\")) or any(
            part != part.rstrip(" .") or ":" in part or PureWindowsPath(part).is_reserved()
            for part in path.parts[1:]
        )
    ):
        raise SetupError(f"Expected an ordinary Windows path: {path}")
    info = None
    for component in (*reversed(path.parents), path):
        try:
            info = _native(component).lstat()
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise SetupError(f"Symbolic links and reparse points are forbidden: {component}")
        if component != path and not stat.S_ISDIR(info.st_mode):
            raise SetupError(f"Expected a directory: {component}")
    return info


def _read(path: Path) -> FileData | None:
    info = _checked_path(path)
    if info is None:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SetupError(f"Expected an ordinary file: {path}")
    if info.st_size > MAX_BYTES:
        raise SetupError(f"File exceeds the setup size limit: {path}")
    try:
        with _native(path).open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise SetupError(f"File exceeds the setup size limit: {path}")
        return FileData(data.decode("utf-8"), info.st_mtime_ns)
    except UnicodeError:
        raise SetupError(f"Expected UTF-8 text: {path}") from None


def _write(path: Path, data: bytes, mtime: int | None = None) -> None:
    _checked_path(path)
    # The sibling temporary name can cross the limit even when the target fits.
    parent = _native(path.parent / ".setup-sync-XXXXXXXX").parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".setup-sync-", dir=parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mtime is not None:
            os.utime(temporary, ns=(mtime, mtime))
        _replace_with_retry(temporary, _native(path))
    finally:
        temporary.unlink(missing_ok=True)


def _safe_name(name: str) -> bool:
    return (
        bool(name)
        and name == name.rstrip(" .")
        and name not in {".", ".."}
        and not PureWindowsPath(name).is_reserved()
        and not re.search(r'[/\\:<>|?*"\x00-\x1f\x7f\ud800-\udfff]', name)
        and not re.search(r"^(?:\.?credentials?|\.?env|id_(?:rsa|ed25519)|"
                          r"auth|sessions?|events?|quarantine)(?:\.|$)", name, re.I)
    )


def _archive_name(name: str) -> list[str]:
    parts = name.split("/")
    if not all(_safe_name(part) for part in parts):
        raise SetupError("Bundle contains an unsafe file name")
    _scan(name, "manifest file name")
    return parts


def _scan(content: str, name: str, line_number: int = 1) -> None:
    for number, line in enumerate(content.splitlines(), line_number):
        if SECRET_TEXT.search(line.lstrip("\ufeff")):
            raise SetupError(f"Possible secret in {name}, line {number}")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise SetupError("Duplicate JSON key")
        result[key] = value
    return result


def _scan_json_strings(content: str, name: str, line: int = 1) -> None:
    # Scan decoded strings too, retaining the source line through JSON escapes.
    position = 0
    for token in JSON_STRING.finditer(content):
        line += content.count("\n", position, token.start())
        position = token.end()
        value = json.loads(token[0])
        if any(SECRET_TEXT.search(part.lstrip("\ufeff")) for part in value.splitlines()) or (
            SECRET_KEY.fullmatch(value) and JSON_VALUE.match(content, token.end())
        ):
            raise SetupError(f"Possible secret in {name}, line {line}")


def _json_object(content: str, name: str, *, scan: bool = False) -> dict:
    if scan:
        _scan(content, name)
    try:
        value = json.loads(content.removeprefix("\ufeff"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise SetupError(f"Invalid JSON object in {name}") from None
    if not isinstance(value, dict):
        raise SetupError(f"Expected a JSON object in {name}")
    if scan:
        _scan_json_strings(content, name)
    return value


def _json_text(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _read_settings(content: str) -> dict[str, str]:
    data = _json_object(content, SETTINGS, scan=True)
    for key, value in data.items():
        if (key not in SETTINGS_PATTERNS or not isinstance(value, str)
                or not re.fullmatch(SETTINGS_PATTERNS[key], value, flags=re.IGNORECASE)):
            raise SetupError(f"Invalid or unapproved setting in {SETTINGS}")
    return data


def load_setting_defaults() -> None:
    """Restored settings are defaults for broker CLI commands; explicit env wins."""
    local = _read(broker_home().absolute() / SETTINGS)
    if local is not None:
        for key, value in _read_settings(local.content).items():
            os.environ.setdefault(key, value)


def _note_records(content: str, name: str, *, scan: bool = False) -> list[dict]:
    if scan:
        _scan(content, name)
    records = []
    for number, line in enumerate(content.splitlines(), 1):
        if not line.strip():
            continue
        try:
            value = _json_object(line, name)
        except SetupError:
            raise SetupError(f"Invalid note record in {name}, line {number}") from None
        if scan:
            _scan_json_strings(line, name, number)
        if value.get("type") not in ("note", "status") or not isinstance(value.get("id"), str):
            raise SetupError(f"Invalid note record in {name}, line {number}")
        records.append(value)
    return records


def _dump_notes(records: list[dict]) -> str:
    return "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)


def _current_notes(records: list[dict]) -> list[dict]:
    notes, statuses = {}, {}
    for record in records:
        if record["type"] == "note":
            notes[record["id"]] = record
        elif record["id"] in notes:
            statuses[record["id"]] = record
    return [*notes.values(), *statuses.values()]


def _absolute(value: str) -> PureWindowsPath | PurePosixPath | None:
    if not isinstance(value, str) or "\0" in value or value.startswith(("\\\\?\\", "\\\\.\\")):
        return None
    candidate = PureWindowsPath(value)
    if not candidate.is_absolute() or value.startswith("/") and not value.startswith("//"):
        candidate = PurePosixPath(value)
    if candidate.is_absolute() and ".." not in candidate.parts:
        return candidate
    return None


def _root(value: str) -> PureWindowsPath | PurePosixPath:
    candidate = _absolute(value)
    if candidate is None:
        raise SetupError("Project roots must be absolute paths without parent traversal")
    _scan(value, "project root")
    return candidate


def _claude_bucket(root: PureWindowsPath | PurePosixPath) -> str:
    # Same encoding as agent_broker_mcp.claude_bucket_name, verified against Claude buckets.
    return re.sub(r"[^A-Za-z0-9]", "-", str(root))


def _structured_roots(name: str, config: dict) -> list[str]:
    if name == REGISTRY:
        return [str(_root(entry["root"])) for entry in config.values()
                if isinstance(entry, dict) and "root" in entry]
    git = config.get("git")
    switchboard = config.get("switchboard")
    match = switchboard.get("match") if isinstance(switchboard, dict) else None
    candidates = [git.get("repo")] if isinstance(git, dict) else []
    if isinstance(match, dict) and isinstance(match.get("root_prefixes"), list):
        candidates.extend(match["root_prefixes"])
    if isinstance(config.get("areas"), list):
        candidates.extend(area.get("worktree") for area in config["areas"] if isinstance(area, dict))
    return [str(path) for value in candidates if (path := _absolute(value)) is not None]


def _children(path: Path) -> list[Path]:
    info = _checked_path(path)
    if info is None:
        return []
    if not stat.S_ISDIR(info.st_mode):
        raise SetupError(f"Expected a directory: {path}")
    return sorted(path / item.name for item in _native(path).iterdir())


def _export_manifest(loc: Locations, history: bool, extra_roots: list[str]) -> dict:
    files = []
    roots = {_root(value) for value in extra_roots}
    map_roots = set()

    def add(name: str, path: Path, root: str | None = None) -> None:
        item = _read(path)
        if item is None:
            return
        content = item.content
        _archive_name(name)
        if name.endswith(".json"):
            data = _json_object(content, name, scan=True)
            if name == REGISTRY:
                roots.update(map(_root, _structured_roots(name, data)))
            elif path.name == "map_config.json":
                map_roots.update(map(_root, _structured_roots(name, data)))
        elif path.name == "notes.jsonl":
            records = _note_records(content, name, scan=True)
            if not history:
                content = _dump_notes(_current_notes(records))
        files.append({"name": name, "mtime": item.mtime, "text": content, "root": root})

    hierarchy = HierarchyPaths(loc.home, loc.broker)
    for name, field in HOST_FILES.items():
        add(name, getattr(hierarchy, field))
    add(RULEBOOK, loc.broker / RULEBOOK)
    add(REGISTRY, loc.registry)
    for project in _children(loc.broker / "projects"):
        if (PROJECT_ID_REGEX.fullmatch(project.name) and _safe_name(project.name)
                and not stat.S_ISREG(_native(project).lstat().st_mode)):
            for filename in PROJECT_FILES:
                add(f"projects/{project.name}/{filename}", project / filename)
    parents = tuple(roots)
    roots.update(root for root in map_roots if not any(root.is_relative_to(parent) for parent in parents))

    # Bucket names cannot be decoded uniquely. Match them against known roots.
    known = roots | {_root(str(Path.cwd())), _root(str(loc.home))}
    buckets = {}
    for root in known:
        buckets.setdefault(_claude_bucket(root).casefold(), []).append(root)
    for bucket in _children(loc.claude_projects):
        if not stat.S_ISDIR(_native(bucket).lstat().st_mode) or not _safe_name(bucket.name):
            continue
        markdown = [path for path in _children(bucket / "memory")
                    if path.suffix.lower() == ".md" and _safe_name(path.name)]
        if not markdown:
            continue
        matches = buckets.get(bucket.name.casefold(), [])
        if len(matches) != 1:
            _scan(bucket.name, "Claude memory bucket")
            raise SetupError(f"Supply an unambiguous source root with --project-root for {bucket.name}")
        root = matches[0]
        roots.add(root)
        for path in markdown:
            add(f"memory/{bucket.name}/{path.name}", path, str(root))

    settings_file = _read(loc.broker / SETTINGS)
    settings = _read_settings(settings_file.content) if settings_file else {}
    settings.update({key: os.environ[key] for key in SETTINGS_PATTERNS if key in os.environ})
    if settings:
        content = _json_text(settings)
        _read_settings(content)
        files.append({"name": SETTINGS, "mtime": 0, "text": content, "root": None})
    return {
        "roots": sorted(map(str, roots)),
        "broker_home": str(loc.broker),
        "registry_dir": str(loc.registry.parent),
        "history": history,
        "files": files,
    }


def _crypto():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise SetupError("Encrypted setup sync requires the cryptography package") from None
    return AESGCM, InvalidTag


def _key(passphrase: str, salt: bytes) -> bytes:
    if not passphrase:
        raise SetupError("A nonempty bundle passphrase is required")
    n, r, p = KDF
    return hashlib.scrypt(passphrase.encode("utf-8"), salt=salt, n=n, r=r, p=p,
                          maxmem=256 * 1024 * 1024, dklen=32)


def _encrypt(manifest: dict, passphrase: str) -> bytes:
    aesgcm, _ = _crypto()
    salt, nonce = os.urandom(16), os.urandom(12)
    header = HEADER.pack(MAGIC, *KDF, salt, nonce)
    payload = _json_text(manifest).encode("utf-8")
    if len(payload) > MAX_BYTES - HEADER.size - 16:
        raise SetupError("Encrypted setup exceeds the size limit")
    return header + aesgcm(_key(passphrase, salt)).encrypt(nonce, payload, header)


def _decrypt(bundle: bytes, passphrase: str) -> dict:
    aesgcm, invalid_tag = _crypto()
    if not HEADER.size + 16 <= len(bundle) <= MAX_BYTES:
        raise SetupError("Invalid setup bundle length")
    magic, n, r, p, salt, nonce = HEADER.unpack_from(bundle)
    if magic != MAGIC or (n, r, p) != KDF:
        raise SetupError("Unsupported setup bundle header")
    try:
        payload = aesgcm(_key(passphrase, salt)).decrypt(
            nonce, bundle[HEADER.size:], bundle[:HEADER.size])
    except invalid_tag:
        raise SetupError("Bundle authentication failed. Check the passphrase and file integrity.") from None
    try:
        return _json_object(payload.decode("utf-8"), "bundle manifest")
    except UnicodeError:
        raise SetupError("Invalid setup bundle encoding") from None


def _bundle_bytes(path: Path) -> bytes:
    info = _checked_path(path)
    if info is None:
        raise SetupError(f"Encrypted setup bundle is missing: {path}")
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
        raise SetupError("Expected an ordinary encrypted setup bundle within the size limit")
    with _native(path).open("rb") as stream:
        return stream.read(MAX_BYTES + 1)


def _check_bundle_target(path: Path) -> None:
    info = _checked_path(path)
    if info is not None:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise SetupError(f"Expected an ordinary bundle target: {path}")
        with _native(path).open("rb") as stream:
            if stream.read(len(MAGIC)) != MAGIC:
                raise SetupError(f"Refusing to replace a non-bundle file: {path}")


def _check_export_target(path: Path, checkout: Path) -> None:
    _checked_path(path)
    if path.is_relative_to(checkout):
        raise SetupError(f"Export target is inside the broker repository: {path}")
    for parent in path.parents:
        for marker in (parent / ".git", parent / "HEAD"):
            try:
                _native(marker).lstat()
            except FileNotFoundError:
                continue
            if marker.name == ".git" or (parent / "objects").is_dir():
                raise SetupError(f"Export target is inside a Git checkout or repository: {path}")
    _check_bundle_target(path)


def export_setup(loc: Locations, target: Path, passphrase: str, *, history: bool = False,
                 project_roots: list[str] | None = None) -> None:
    for path in {target, loc.cache}:
        _check_export_target(path, loc.checkout)
    manifest = _export_manifest(loc, history, project_roots or [])
    _validate_manifest(manifest)
    bundle = _encrypt(manifest, passphrase)
    if target != loc.cache:
        _write(target, bundle)
    _write(loc.cache, bundle)


def _validate_manifest(manifest: dict) -> tuple[set, list[dict]]:
    if (set(manifest) != {"roots", "broker_home", "registry_dir", "history", "files"}
            or not isinstance(manifest["roots"], list) or not isinstance(manifest["files"], list)
            or type(manifest["history"]) is not bool):
        raise SetupError("Invalid setup manifest")
    roots = {_root(value) for value in manifest["roots"]}
    if len(roots) != len(manifest["roots"]):
        raise SetupError("Duplicate source project root")
    _root(manifest["broker_home"])
    _root(manifest["registry_dir"])
    seen = set()
    for item in manifest["files"]:
        if (not isinstance(item, dict) or set(item) != {"name", "mtime", "text", "root"}
                or not isinstance(item["name"], str) or not isinstance(item["text"], str)
                or type(item["mtime"]) is not int or not 0 <= item["mtime"] < 2**63):
            raise SetupError("Invalid file record in setup manifest")
        name = item["name"]
        parts = _archive_name(name)
        if name.casefold() in seen:
            raise SetupError("Duplicate file in setup manifest")
        seen.add(name.casefold())
        if len(parts) == 3 and parts[0] == "memory" and parts[2].lower().endswith(".md"):
            root = _root(item["root"])
            if root not in roots or _claude_bucket(root).casefold() != parts[1].casefold():
                raise SetupError("Invalid Claude memory root or bucket in setup manifest")
        else:
            allowed_project = (
                len(parts) == 3 and parts[0] == "projects"
                and PROJECT_ID_REGEX.fullmatch(parts[1]) and parts[2] in PROJECT_FILES
            )
            if (not allowed_project and name not in {*HOST_FILES, REGISTRY, SETTINGS, RULEBOOK}
                    or item["root"] is not None):
                raise SetupError("Bundle contains a file outside the setup allowlist")
        _scan(item["text"], name)
        if name == SETTINGS:
            _read_settings(item["text"])
        elif name == RULEBOOK:
            try:
                replay_owner_rules(item["text"])
            except ValueError as exc:
                raise SetupError(str(exc)) from None
            _scan_json_strings(item["text"], name)
        elif name.endswith(".json"):
            data = _json_object(item["text"], name, scan=True)
            if name == REGISTRY or name.endswith("/map_config.json"):
                for value in _structured_roots(name, data):
                    source = _root(value)
                    if source not in roots and (
                        name == REGISTRY or not any(source.is_relative_to(base) for base in roots)
                    ):
                        raise SetupError("Setup manifest is missing a project root")
        elif name.endswith("/notes.jsonl"):
            records = _note_records(item["text"], name, scan=True)
            if not manifest["history"] and records != _current_notes(records):
                raise SetupError("Note history requires the history flag")
    return roots, manifest["files"]


def _mappings(roots: set, arguments: list[str]) -> dict:
    mapped = {}
    for argument in arguments:
        separators = [index for index, char in enumerate(argument) if char == "="]
        if not separators:
            raise SetupError("Use --map OLD_ROOT=NEW_ROOT")
        candidates = [(source, destination) for index in separators
                      if (source := _absolute(argument[:index])) in roots
                      and (destination := Path(argument[index + 1:])).is_absolute()]
        if len(candidates) != 1:
            raise SetupError("Each --map must name a source root and a unique absolute local destination")
        source, destination = candidates[0]
        if source in mapped:
            raise SetupError(f"Repeated source root: {source}")
        info = _checked_path(destination)
        if info is not None and not stat.S_ISDIR(info.st_mode):
            raise SetupError(f"Mapped destination must be a directory: {destination}")
        mapped[source] = destination
    if missing := roots - mapped.keys():
        raise SetupError("Missing --map for: " + ", ".join(sorted(map(str, missing))))
    if len({_claude_bucket(path).casefold() for path in mapped.values()}) != len(mapped):
        raise SetupError("Mapped roots collide in the destination Claude project folders")
    return mapped


def _remap_json(value: object, mappings: list, notice, path_field: bool = False) -> object:
    if isinstance(value, dict):
        return {key: _remap_json(item, mappings, notice, key in PATH_KEYS)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_remap_json(item, mappings, notice, path_field) for item in value]
    if isinstance(value, str) and path_field and (source := _absolute(value)) is not None:
        for old, new in mappings:
            if type(source) is type(old) and source.is_relative_to(old):
                return str(new.joinpath(*source.relative_to(old).parts))
    if isinstance(value, str) and PROSE_PATH.search(value):
        notice()
    return value


def _merge_json(local: dict, incoming: dict) -> dict:
    merged = local.copy()
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_json(merged[key], value)
        else:
            merged[key] = value
    return merged


def _merge_notes(local: list[dict], incoming: list[dict]) -> list[dict]:
    notes, statuses = {}, {}
    for record in [*local, *incoming]:
        if record["type"] == "note":
            previous = notes.get(record["id"])
            if previous is None or str(record.get("created_at") or "") > str(previous.get("created_at") or ""):
                notes[record["id"]] = record
        else:
            key = json.dumps(record, sort_keys=True)
            statuses.setdefault(key, record)
    return [*notes.values(), *sorted(statuses.values(), key=lambda row: str(row.get("ts") or ""))]


def _index_target(line: str) -> str | None:
    match = INDEX_ENTRY.match(line)
    if match:
        return (match.group(1) or match.group(2)).replace("\\", "/").removeprefix("./")
    return None


def _merge_index(local: FileData, incoming: FileData) -> str:
    lines = local.content.splitlines(keepends=True)
    positions = {key: index for index, line in enumerate(lines) if (key := _index_target(line))}
    ending = "\r\n" if "\r\n" in local.content else "\n"
    for line in incoming.content.splitlines():
        key = _index_target(line)
        if key is None:
            continue
        if key not in positions:
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += ending
            positions[key] = len(lines)
            lines.append(line + ending)
        elif incoming.mtime > local.mtime:
            lines[positions[key]] = line + ending
    return "".join(lines)


def _managed_span(content: str, name: str) -> tuple[int, int] | None:
    matches = list(BLOCK_START_RE.finditer(content))
    if not matches and "agent-switchboard:cost-routing:" not in content:
        return None
    if len(matches) == 1 and content.count(BLOCK_END) == 1:
        start = matches[0].start()
        end = content.find(BLOCK_END, matches[0].end())
        if end >= 0:
            end += len(BLOCK_END)
            block = content[start:end].replace("\r\n", "\n")
            if _block_checksum_valid(block):
                return start, end
    raise SetupError(f"Invalid managed routing block in {name}")


def _merge_rule(local: str, incoming: str, name: str) -> str:
    span = _managed_span(incoming, name)
    if span is None:
        return local
    block = incoming[slice(*span)]
    ending = "\r\n" if "\r\n" in local else "\n"
    if local:
        block = block.replace("\r\n", "\n").replace("\n", ending)
    span = _managed_span(local, name)
    if span is not None:
        return local[:span[0]] + block + local[span[1]:]
    separator = "" if not local else ending if local.endswith("\n") else ending * 2
    return local + separator + block + ending


@dataclass(frozen=True)
class Change:
    target: Path
    before: FileData | None
    after: FileData
    backup: Path | None


def _plan(loc: Locations, manifest: dict, map_args: list[str]) -> tuple[list[Change], list[str]]:
    roots, items = _validate_manifest(manifest)
    mapped = _mappings(roots, map_args)
    redirects = {
        _root(manifest["broker_home"]): loc.broker,
        _root(manifest["registry_dir"]): loc.registry.parent,
    }
    redirects.update(mapped)
    ordered = sorted(redirects.items(), key=lambda pair: len(pair[0].parts), reverse=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup_root = loc.broker / "setup-backups" / stamp
    hierarchy = HierarchyPaths(loc.home, loc.broker)
    plan = []
    messages = [f"Map {old} -> {new}" for old, new in mapped.items()]
    claimed = set()

    def claim(target: Path) -> None:
        # Windows is case-insensitive by default. Reject portable name collisions.
        key = str(target).casefold()
        if key in claimed:
            raise SetupError(f"Setup entries collide at {target}")
        claimed.add(key)

    def add(target: Path, old: FileData | None, new: FileData, name: str) -> None:
        if old is not None and old.content == new.content:
            messages.append(f"Keep {target} (unchanged)")
            return
        backup = backup_root.joinpath(*name.split("/")) if old is not None else None
        if backup is not None:
            claim(backup)
            if _checked_path(backup) is not None:
                raise SetupError(f"Backup target already exists: {backup}")
            messages.append(f"Backup {target} -> {backup}")
        messages.append(f"{'Update' if old else 'Create'} {target}")
        plan.append(Change(target, old, new, backup))

    for item in items:
        name = item["name"]
        incoming = FileData(item["text"], item["mtime"])
        parts = name.split("/")
        if name in HOST_FILES:
            target = getattr(hierarchy, HOST_FILES[name])
        elif name == REGISTRY:
            target = loc.registry
        elif parts[0] == "memory":
            bucket = _claude_bucket(mapped[_root(item["root"])])
            target = loc.claude_projects / bucket / "memory" / parts[2]
        else:
            target = loc.broker.joinpath(*parts)
        claim(target)
        local = _read(target)
        local_text = local.content if local else ""
        mtime = max(incoming.mtime, local.mtime) if local else incoming.mtime
        content = incoming.content
        if name in HOST_FILES:
            content = _merge_rule(local_text, content, name)
            if content == local_text and not local:
                messages.append(f"Skip {target} (no managed block)")
                continue
        elif name == RULEBOOK:
            if local_text.startswith(content):
                content = local_text
            elif not content.startswith(local_text):
                raise SetupError("Local and imported owner rulebook histories diverge")
        elif name.endswith(".json"):
            data = _json_object(content, name)
            if name != SETTINGS:
                notice = f"Unresolved absolute path in {name}"
                data = _remap_json(data, ordered, lambda: messages.append(notice) if notice not in messages else None)
            if local:
                existing = _read_settings(local_text) if name == SETTINGS else _json_object(local_text, name)
                data = _merge_json(existing, data)
                if data == existing:
                    messages.append(f"Keep {target} (unchanged)")
                    continue
            content = _json_text(data)
        elif name.endswith("/notes.jsonl"):
            merged = _merge_notes(_note_records(local_text, name), _note_records(content, name))
            content = _dump_notes(merged)
        elif local and target.name.upper() == "MEMORY.MD":
            content = _merge_index(local, incoming)
        elif local and local_text != content:
            incoming_wins = incoming.mtime > local.mtime
            loser = local if incoming_wins else incoming
            if not incoming_wins:
                content = local_text
            # Use content identity so replaying an import reuses the same sidecar.
            digest = hashlib.sha256(loser.content.encode("utf-8")).hexdigest()[:16]
            sidecar = target.with_name(f"{target.stem}.conflict-{digest}{target.suffix}")
            claim(sidecar)
            saved = _read(sidecar)
            if saved is not None and saved.content != loser.content:
                raise SetupError(f"Conflict sidecar already has different content: {sidecar}")
            add(sidecar, saved, loser, name)
        if not name.endswith(".json"):
            for number, line in enumerate(incoming.content.splitlines(), 1):
                if PROSE_PATH.search(line):
                    messages.append(f"Unresolved absolute path in {name}, line {number}")
        add(target, local, FileData(content, mtime), name)
    return plan, messages


def import_setup(loc: Locations, source: Path, passphrase: str, map_args: list[str],
                 *, dry_run: bool = False) -> list[str]:
    manifest = _decrypt(_bundle_bytes(source), passphrase)
    plan, messages = _plan(loc, manifest, map_args)
    if not dry_run and plan:
        lock = loc.broker / "setup-sync.lock"
        _checked_path(lock)
        with ExitStack() as locks:
            locks.enter_context(FileLock(lock))
            if any(change.target == loc.broker / RULEBOOK for change in plan):
                locks.enter_context(rulebook_write_lock(loc.broker))
            for change in plan:
                if _read(change.target) != change.before:
                    raise SetupError(f"Destination changed during setup planning: {change.target}")
            for change in plan:
                if change.backup is not None:
                    _write(change.backup, change.before.content.encode("utf-8"), change.before.mtime)
            for change in plan:
                if _read(change.target) != change.before:
                    raise SetupError(f"Destination changed during setup import: {change.target}")
                _write(change.target, change.after.content.encode("utf-8"), change.after.mtime or None)
    return messages


def _process(command: list[str], cwd: Path, *, env: dict | None = None,
             data: bytes | None = None) -> str:
    input_args = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    try:
        result = subprocess.run(
            command, cwd=cwd, env=env, capture_output=True, timeout=60, check=False, **input_args,
        )
    except FileNotFoundError:
        raise SetupError(f"{command[0]} is required for setup push") from None
    except (OSError, subprocess.TimeoutExpired):
        raise SetupError(f"{command[0]} could not complete setup push") from None
    if result.returncode:
        # Git/gh errors can echo configured URLs, so do not replay their output.
        raise SetupError(f"{command[0]} could not complete setup push (exit {result.returncode})")
    return result.stdout.decode("utf-8", errors="replace")


def _git(repo: Path, *args: str, data: bytes | None = None, index: Path | None = None) -> str:
    # Git's repository/index overrides could redirect a commit into a different checkout.
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GIT_") or key in {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM"}}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    # Respect the owner's own git configuration (hooks and commit signing stay enabled).
    return _process(["git", "-c", "core.fsmonitor=false", "-c", "core.splitIndex=false", *args],
                    repo, env=env, data=data)


def _verified_remote(loc: Locations, repo: Path) -> str:
    info = _checked_path(repo)
    if info is None or not stat.S_ISDIR(info.st_mode):
        raise SetupError("Setup push requires an existing local clone")
    if repo.is_relative_to(loc.checkout):
        raise SetupError("Setup push refuses the broker repository")
    root = Path(_git(repo, "rev-parse", "--show-toplevel").rstrip("\r\n"))
    if repo != root:
        raise SetupError("Supply the root of an existing local clone")
    if all((repo / part).is_file() for part in
           ("agent_broker_entry.py", "agent-broker.spec", "switchboard_version.py")):
        raise SetupError("Setup push refuses the broker repository")
    remotes = _git(repo, "remote").splitlines()
    if not remotes:
        raise SetupError("Setup push requires a verified private GitHub remote")
    verified = set()
    gh_env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
    for remote in remotes:
        urls = []
        for flags in (("--all",), ("--all", "--push")):
            values = _git(repo, "remote", "get-url", *flags, "--", remote).splitlines()
            if not values:
                raise SetupError("Every fetch and push URL must be a verified private GitHub repository")
            urls.extend(values)
        for url in urls:
            match = REMOTE_URL.fullmatch(url)
            if match is None:
                raise SetupError("Every fetch and push URL must be a verified private GitHub repository")
            slug = match.group(1).lower()
            if slug.endswith("/mcp-agent-switchboard"):
                raise SetupError("Setup push refuses the broker repository")
            if slug not in verified:
                response = _process(["gh", "repo", "view", f"github.com/{slug}", "--json", "visibility"],
                                    repo, env=gh_env)
                data = _json_object(response, "GitHub visibility response")
                if data.get("visibility") != "PRIVATE":
                    raise SetupError("Every fetch and push URL must be a verified private GitHub repository")
                verified.add(slug)
    return "origin" if "origin" in remotes else remotes[0]


def push_setup(loc: Locations, repo: Path, passphrase: str, *, confirm_push: bool = False) -> str:
    remote = _verified_remote(loc, repo)
    bundle = _bundle_bytes(loc.cache)
    _validate_manifest(_decrypt(bundle, passphrase))
    branch = _git(repo, "symbolic-ref", "HEAD").strip()
    if not branch.startswith("refs/heads/"):
        raise SetupError("Setup push requires a checked-out branch")
    head = _git(repo, "rev-parse", "--verify", "HEAD").strip()
    if _git(repo, "diff", "--cached", "--name-only", "-z"):
        raise SetupError("Setup push requires an index without staged changes")
    target = repo / BUNDLE_NAME
    _check_bundle_target(target)
    _write(target, bundle)
    blob = _git(repo, "hash-object", "-w", "--no-filters", "--stdin", data=bundle).strip()
    cacheinfo = f"100644,{blob},{BUNDLE_NAME}"
    # Start from HEAD so unrelated staged edits cannot enter the setup commit.
    with tempfile.TemporaryDirectory(prefix="setup-sync-", dir=loc.cache.parent) as temporary:
        index = Path(temporary) / "index"
        _git(repo, "read-tree", head, index=index)
        _git(repo, "update-index", "--add", "--cacheinfo", cacheinfo, index=index)
        tree = _git(repo, "write-tree", index=index).strip()
    if tree != _git(repo, "rev-parse", f"{head}^{{tree}}").strip():
        commit = _git(repo, "commit-tree", tree, "-p", head, "-m",
                      "Update encrypted Agent Switchboard setup").strip()
        _git(repo, "update-ref", "-m", "Update encrypted Agent Switchboard setup", branch, commit, head)
        _git(repo, "update-index", "--add", "--cacheinfo", cacheinfo)
    command = ["git", "push", "--no-verify", "--recurse-submodules=no", "--no-follow-tags",
               "--", remote, f"{branch}:{branch}"]
    if confirm_push:
        if _verified_remote(loc, repo) != remote:
            raise SetupError("The verified push remote changed")
        _git(repo, *command[1:])
        return f"Pushed encrypted setup to {remote}"
    if os.name == "nt":
        invocation = " ".join(arg if re.fullmatch(r"[\w.:-]+", arg)
                              else "'" + arg.replace("'", "''") + "'" for arg in command)
    else:
        invocation = shlex.join(command)
    return f"In {repo}, run {invocation}"


def _passphrase(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except (getpass.GetPassWarning, EOFError):
            raise SetupError("A private interactive terminal is required for the passphrase") from None


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="agent-switchboard setup")
    subcommands = parser.add_subparsers(dest="action", required=True)
    export = subcommands.add_parser("export", help="write an encrypted setup bundle")
    export.add_argument("--out", type=Path, required=True)
    export.add_argument("--include-history", action="store_true", help="include prior note reviews")
    export.add_argument("--project-root", action="append", default=[],
                        help="source root for an unregistered Claude memory bucket (repeatable)")
    restore = subcommands.add_parser("import", help="merge an encrypted setup")
    restore.add_argument("file", type=Path)
    restore.add_argument("--map", action="append", default=[], metavar="OLD_ROOT=NEW_ROOT")
    restore.add_argument("--dry-run", action="store_true")
    push = subcommands.add_parser("push", help="commit the last export to a verified private clone")
    push.add_argument("--repo", type=Path, required=True)
    push.add_argument("--confirm-push", action="store_true")
    args = parser.parse_args(argv)
    try:
        _crypto()
        locations = Locations.current()
        if args.action == "export":
            target = args.out.expanduser().absolute()
            _check_export_target(target, locations.checkout)
            passphrase = _passphrase("New bundle passphrase: ")
            if passphrase != _passphrase("Confirm bundle passphrase: "):
                raise SetupError("Passphrases did not match")
            export_setup(locations, target, passphrase, history=args.include_history,
                         project_roots=args.project_root)
            print(f"Exported encrypted setup to {target}")
        elif args.action == "import":
            messages = import_setup(locations, args.file.expanduser().absolute(),
                                    _passphrase("Bundle passphrase: "), args.map, dry_run=args.dry_run)
            if args.dry_run:
                print("Dry run")
            print("\n".join(messages) if messages else "No setup changes")
        else:
            print(push_setup(locations, args.repo.expanduser().absolute(),
                             _passphrase("Bundle passphrase: "), confirm_push=args.confirm_push))
        return 0
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Setup sync error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Setup sync cancelled", file=sys.stderr)
        return 130
