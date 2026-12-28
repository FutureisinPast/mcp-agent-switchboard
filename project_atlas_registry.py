"""Read and update the machine-local project registry used by Atlas."""

from __future__ import annotations

from contextlib import nullcontext
import copy
from datetime import datetime, timezone
import itertools
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from atomic_io import FileLock, atomic_write_text
from project_notes import _project_dir, validate_project_id


ATLAS_SCHEMA_VERSION = 1
SOURCE_KINDS = ("git", "docs", "ledger", "notes", "folder", "manifest")
SCAN_KINDS = frozenset({"folder", "manifest"})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class AtlasRegistryError(ValueError):
    """A malformed registry or Atlas block."""


def code_graph_home(home: Path | str | None = None) -> Path:
    """Resolve the adapter runtime home."""
    if home is not None:
        return Path(home)
    override = os.environ.get("AGENT_BROKER_CODE_GRAPH_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agent-broker" / "code-graph"


def registry_path(home: Path | str | None = None) -> Path:
    """Resolve the projects-file override, then the configured registry home."""
    override = os.environ.get("AGENT_BROKER_CODE_GRAPH_PROJECTS")
    if override:
        return Path(override).expanduser()
    if home is None and not os.environ.get("AGENT_BROKER_CODE_GRAPH_HOME"):
        broker_home = os.environ.get("AGENT_BROKER_HOME")
        if broker_home:
            return Path(broker_home).expanduser() / "code-graph" / "projects.json"
    return code_graph_home(home) / "projects.json"


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise AtlasRegistryError(f"{field} must be a non-empty string")
    return value


def _text_list(value: Any, field: str) -> None:
    if not isinstance(value, list):
        raise AtlasRegistryError(f"{field} must be a list of strings")
    for index, item in enumerate(value):
        _text(item, f"{field}[{index}]")


def _records(value: Any, field: str) -> dict[str, dict[str, Any]]:
    if not isinstance(value, list):
        raise AtlasRegistryError(f"{field} must be a list of objects with unique IDs")
    records = {}
    for index, record in enumerate(value):
        if not isinstance(record, dict):
            raise AtlasRegistryError(f"{field}[{index}] must be an object")
        item_id = record.get("id")
        if not isinstance(item_id, str) or not _ID.fullmatch(item_id):
            raise AtlasRegistryError(f"{field}[{index}].id must be a stable identifier")
        if item_id in records:
            raise AtlasRegistryError(f"{field} contains duplicate id {item_id!r}")
        records[item_id] = record
    return records


def _absolute_path(value: Any, field: str, *, resolve: bool = True) -> Path:
    text = _text(value, field)
    path = Path(text)
    if not path.is_absolute():
        raise AtlasRegistryError(f"{field} must be an absolute path")
    if any(part.rstrip(" ") == ".." for part in text.replace("\\", "/").split("/")):
        raise AtlasRegistryError(f"{field} must not contain parent traversal")
    if not resolve:
        # Keep the original components so capture can reject links by handle.
        if os.name == "nt" and not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
            raise AtlasRegistryError(f"{field} must name a local drive")
        if any(not safe_scan_path(part) for part in path.parts[1:]):
            raise AtlasRegistryError(f"{field} contains an unsafe component")
        return path
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        raise AtlasRegistryError(f"{field} could not be resolved") from None


def safe_scan_path(value: str, *, glob: bool = False) -> bool:
    """Accept only ordinary relative names or relative allowlist patterns."""
    parts = value.replace("\\", "/").split("/") if glob else value.split("/")
    forbidden = ':<>|"' if glob else ':<>|"\\*?'
    return all(
        part and part not in {".", ".."} and part == part.rstrip(" .")
        and not any(char in forbidden or ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in part)
        for part in parts
    )


def scan_area(source: dict, stream: dict) -> str:
    areas = stream["areas"]
    return source.get("area") or (stream["id"] if not areas or stream["id"] in areas else areas[0])


def validate_registry(data: Any) -> None:
    """Validate Atlas blocks, leaving legacy entries and extra fields intact."""
    if not isinstance(data, dict):
        raise AtlasRegistryError("projects.json must be a JSON object")

    roots: dict[str, Path] = {}
    outputs: dict[str, Path] = {}
    for project_id, entry in data.items():
        if not isinstance(entry, dict):
            continue
        # Legacy paths retain their existing interpretation. Only absolute paths
        # can be code-graph output directories.
        out_dir = entry.get("out_dir")
        if isinstance(out_dir, str) and "\0" not in out_dir and Path(out_dir).is_absolute():
            outputs[f"{project_id}.out_dir"] = Path(out_dir)
        if "atlas" not in entry:
            continue

        field = f"{project_id}.atlas"
        atlas = entry["atlas"]
        if not isinstance(atlas, dict):
            raise AtlasRegistryError(f"{field} must be an object")
        version = atlas.get("schema_version")
        if type(version) is not int or version != ATLAS_SCHEMA_VERSION:
            raise AtlasRegistryError(f"{field}.schema_version must be {ATLAS_SCHEMA_VERSION}")
        _text(atlas.get("display_name"), f"{field}.display_name")
        member_ids = atlas.get("members", [])
        _text_list(member_ids, f"{field}.members")
        for member_id in member_ids:
            member = data.get(member_id)
            if not isinstance(member, dict) or any(
                not isinstance(member.get(key), str) or not member[key].strip()
                for key in ("root", "out_dir")
            ):
                raise AtlasRegistryError(f"{field}.members must name registered project IDs")

        workstreams = _records(atlas.get("workstreams"), f"{field}.workstreams")
        for stream_id, stream in workstreams.items():
            stream_field = f"{field}.workstreams[{stream_id}]"
            _text(stream.get("label"), f"{stream_field}.label")
            _text_list(stream.get("areas"), f"{stream_field}.areas")

        sources = _records(atlas.get("sources"), f"{field}.sources")
        for source_id, source in sources.items():
            source_field = f"{field}.sources[{source_id}]"
            if source.get("kind") not in SOURCE_KINDS:
                raise AtlasRegistryError(f"{source_field}.kind must be one of {', '.join(SOURCE_KINDS)}")
            workstream = _text(source.get("workstream"), f"{source_field}.workstream")
            if workstream not in workstreams:
                raise AtlasRegistryError(f"{source_field}.workstream must name a declared workstream ID")
            _text_list(source.get("allowlist"), f"{source_field}.allowlist")
            if ("root" in source) == ("ref" in source):
                raise AtlasRegistryError(f"{source_field} must define exactly one of root or ref")
            is_scan = source["kind"] in SCAN_KINDS
            if is_scan:
                if "root" not in source:
                    raise AtlasRegistryError(f"{source_field} must define a root in the registry")
                if len(source_id) > 64 or len(workstream) > 64:
                    raise AtlasRegistryError(f"{source_field} source and workstream IDs must be at most 64 characters")
                is_folder = source["kind"] == "folder"
                if any(not safe_scan_path(pattern.replace("\\", "/"), glob=is_folder)
                       for pattern in source["allowlist"]):
                    allowed = "relative patterns" if is_folder else "explicit relative producer manifest paths"
                    raise AtlasRegistryError(f"{source_field}.allowlist must use safe {allowed}")
                stream = workstreams[workstream]
                if "area" in source and source["area"] not in (stream["areas"] or [workstream]):
                    raise AtlasRegistryError(f"{source_field}.area must belong to its workstream")
            if "root" in source:
                roots[source_field] = _absolute_path(source["root"], f"{source_field}.root", resolve=not is_scan)
            else:
                _text(source["ref"], f"{source_field}.ref")
            if "out_dir" in source:
                outputs[f"{source_field}.out_dir"] = _absolute_path(
                    source["out_dir"], f"{source_field}.out_dir"
                )

    if roots:
        resolved_outputs = {field: Path(os.path.realpath(path)) for field, path in outputs.items()}
        for source_field, root in roots.items():
            for out_field, out_dir in resolved_outputs.items():
                if out_field != f"{source_field}.out_dir" and root.is_relative_to(out_dir):
                    raise AtlasRegistryError(f"{source_field}.root is inside output directory {out_field}")


def load_registry(path: Path | str | None = None) -> dict[str, Any]:
    """Read and validate a registry. A missing file represents an empty registry."""
    target = registry_path() if path is None else Path(path)
    try:
        with target.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        raise AtlasRegistryError(f"projects.json has invalid JSON at line {exc.lineno}, column {exc.colno}") from None
    except UnicodeDecodeError:
        raise AtlasRegistryError("projects.json must be UTF-8") from None
    validate_registry(data)
    return data


def _backup_registry(target: Path) -> Path:
    snapshot = target.read_bytes()
    for attempt in itertools.count():
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        suffix = timestamp if attempt == 0 else f"{timestamp[:-1]}-{attempt}Z"
        backup = target.with_name(f"{target.name}.{suffix}.bak")
        try:
            with backup.open("xb") as stream:
                try:
                    stream.write(snapshot)
                    stream.flush()
                    os.fsync(stream.fileno())
                except BaseException:
                    stream.close()
                    backup.unlink(missing_ok=True)
                    raise
            return backup
        except FileExistsError:
            continue


def _mutate_registry(
    target: Path,
    mutator: Callable[[dict[str, Any]], Any],
    *,
    dry_run: bool = False,
    backup: bool = False,
) -> Any:
    lock = nullcontext() if dry_run else FileLock(target.with_name(f"{target.name}.lock"))
    with lock:
        registry = load_registry(target)
        result = mutator(registry)
        validate_registry(registry)
        if not dry_run:
            content = json.dumps(registry, indent=2, ensure_ascii=False) + "\n"
            if backup and target.exists():
                _backup_registry(target)
            atomic_write_text(target, content)
        return result


def _set_atlas_block(
    project_id: str,
    atlas: dict[str, Any],
    path: Path | str | None = None,
    *,
    replace: bool = False,
    dry_run: bool = False,
    backup: bool = False,
) -> tuple[dict[str, Any], tuple[str, ...], tuple[str, ...]]:
    target = (registry_path() if path is None else Path(path)).resolve()
    field = f"{project_id}.atlas"
    if not isinstance(atlas, dict):
        raise AtlasRegistryError(f"{field} must be an object")

    def _apply(registry: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        if project_id not in registry:
            # The resolver requires paths even for an owner with no repository.
            store = _project_dir(project_id).absolute()
            registry[project_id] = {"root": str(store), "out_dir": str(store / "code-graph")}
        entry = registry[project_id]
        if not isinstance(entry, dict):
            raise AtlasRegistryError(f"{field} requires a project entry object")

        previous = entry.get("atlas", {})
        prev_sources = (
            previous.get("sources", [])
            if isinstance(previous, dict) and isinstance(previous.get("sources"), list)
            else []
        )
        prev_ids = [
            record["id"]
            for record in prev_sources
            if isinstance(record, dict) and isinstance(record.get("id"), str)
        ]

        if replace:
            updated = copy.deepcopy(atlas)
        else:
            updated = {**previous, **atlas}
            for key in ("workstreams", "sources"):
                if key not in atlas:
                    continue
                records = {record["id"]: record for record in previous.get(key, [])}
                for item_id, update in _records(atlas[key], f"{field}.{key}").items():
                    record = {**records.get(item_id, {}), **update}
                    if key == "sources" and ("root" in update) != ("ref" in update):
                        record.pop("ref" if "root" in update else "root", None)
                    records[item_id] = record
                updated[key] = list(records.values())

        entry["atlas"] = updated
        return updated, prev_ids

    updated, prev_ids = _mutate_registry(target, _apply, dry_run=dry_run, backup=backup)
    new_ids = [record["id"] for record in updated["sources"]]
    prev_set, new_set = set(prev_ids), set(new_ids)
    added = tuple(sid for sid in new_ids if sid not in prev_set)
    removed = tuple(sid for sid in prev_ids if sid not in new_set)
    return updated, added, removed


def merge_atlas(
    project_id: str, atlas: dict[str, Any], path: Path | str | None = None,
    *, dry_run: bool = False, backup: bool = False,
) -> dict[str, Any]:
    """Merge a block into the registry and return the validated result.

    Workstreams and sources merge by ID. Supplied areas and allowlists replace
    the corresponding lists on matching records. Dry runs only read the registry.
    """
    updated, _, _ = _set_atlas_block(
        project_id, atlas, path, replace=False, dry_run=dry_run, backup=backup
    )
    return updated


def replace_atlas(
    project_id: str, atlas: dict[str, Any], path: Path | str | None = None,
    *, dry_run: bool = False, backup: bool = False,
) -> dict[str, Any]:
    """Replace one project's whole atlas block in the registry and return it."""
    updated, _, _ = _set_atlas_block(
        project_id, atlas, path, replace=True, dry_run=dry_run, backup=backup
    )
    return updated


def remove_atlas_source(
    project_id: str,
    source_id: str,
    path: Path | str | None = None,
    *,
    dry_run: bool = False,
    backup: bool = True,
) -> dict[str, Any]:
    """Remove one source ID from a project's atlas block after validation and backup."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise AtlasRegistryError("project_id must be a non-empty string")
    _text(source_id, "source_id")
    target = (registry_path() if path is None else Path(path)).resolve()

    def _remove(registry: dict[str, Any]) -> dict[str, Any]:
        entry = registry.get(project_id)
        if not isinstance(entry, dict) or "atlas" not in entry:
            raise AtlasRegistryError(f"Project {project_id!r} has no Atlas configuration")
        atlas = entry["atlas"]
        sources = atlas["sources"]
        match_index = next(
            (index for index, record in enumerate(sources) if record.get("id") == source_id),
            None,
        )
        if match_index is None:
            raise AtlasRegistryError(f"Unknown source id {source_id!r} for project {project_id!r}")
        removed = copy.deepcopy(sources[match_index])
        atlas["sources"] = [*sources[:match_index], *sources[match_index + 1:]]
        return {
            "project": project_id,
            "display_name": atlas["display_name"],
            "removed": removed,
            "remaining": len(atlas["sources"]),
        }

    # Validate before creating even the lock directory, then repeat under the lock.
    result = _mutate_registry(target, _remove, dry_run=True)
    if not dry_run:
        result = _mutate_registry(target, _remove, dry_run=False, backup=backup)
    return result


def apply_profile_changes(
    path: Path,
    *,
    dry_run: bool = False,
    replace: bool = False,
    registry_file: Path | str | None = None,
) -> tuple[str, dict[str, Any], tuple[str, ...], tuple[str, ...]]:
    """Apply one local JSON document and return (project_id, atlas, added, removed)."""
    profile = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(profile, dict) or profile.keys() != {"project_id", "atlas"}:
        raise AtlasRegistryError("Profile must be a JSON object with project_id and atlas fields")
    project_id = profile["project_id"]
    validate_project_id(project_id)
    block = profile["atlas"]
    # Reject invalid input before creating even the lock directory. The actual
    # update validates again under the lock against the current registry.
    updated, added, removed = _set_atlas_block(
        project_id, block, registry_file, replace=replace, dry_run=True
    )
    if not dry_run:
        updated, added, removed = _set_atlas_block(
            project_id, block, registry_file, replace=replace, dry_run=False, backup=True
        )
    return project_id, updated, added, removed


def apply_profile(
    path: Path,
    *,
    dry_run: bool = False,
    replace: bool = False,
    registry_file: Path | str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Apply one local JSON document containing project_id and atlas fields."""
    project_id, updated, _, _ = apply_profile_changes(
        path, dry_run=dry_run, replace=replace, registry_file=registry_file
    )
    return project_id, updated
