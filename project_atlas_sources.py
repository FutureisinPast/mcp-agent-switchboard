"""Translate registry Atlas profiles and capture read-only source revisions."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import errno
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from typing import Callable

from project_atlas_registry import SCAN_KINDS, registry_path, safe_scan_path, scan_area
import project_resolver


SWITCHBOARD_AREAS = {
    "code-graph": ("Code Graph / Graphify", (
        "code_graph_bridge.py:CodeGraphBridge", "code_graph_runtime/gfy_adapter.py:main",
    )),
    "context-manager": ("Context Manager", (
        "agent_broker_mcp.py:get_context_pack", "agent_broker_mcp.py:get_latest_context_snapshot",
        "agent_broker_mcp.py:compact_topic", "agent_broker_mcp.py:get_chat_bootstrap",
    )),
    "project-briefs": ("Project Briefs and Notes", (
        "project_notes.py:render_brief", "project_notes.py:review_note", "agent_broker_mcp.py:project_brief",
    )),
    "work-memory": ("Work Memory", (
        "agent_broker_mcp.py:record_work_memory", "agent_broker_mcp.py:get_work_memory",
    )),
    "model-routing": ("Model Routing and Consults", (
        "agent_broker_mcp.py:route_agent_task", "agent_broker_mcp.py:consult_decision",
    )),
    "routing-gate": ("Routing Gate", ("routing_gate.py:main",)),
    "attestation": ("Attestation", (
        "agent_broker_mcp.py:_resolve_flash_attestation", "agent_broker_mcp.py:codex_model_attested",
        "agent_broker_mcp.py:claude_model_attested",
    )),
    "project-map": ("Project Map", (
        "project_map.py:import_history", "project_map_import.py:run_import",
        "project_map_index.py:catch_up", "project_map_export.py:build_graph",
    )),
    "output-discipline": ("Output Discipline", (
        "agent_broker_mcp.py:GENERIC_GROUND_RULES", "agent_broker_mcp.py:TASK_CONTRACTS",
        "agent_broker_mcp.py:TASK_BUDGETS", "agent_broker_mcp.py:apply_response_envelope_budget",
    )),
}


def switchboard_atlas(project_id: str, branch: str = "HEAD") -> dict:
    """Return a profile template for local registration, without writing it."""
    workstream = "switchboard"
    sources = [
        {"id": "repo", "kind": "git", "ref": project_id, "branches": [branch]},
        {"id": "docs", "kind": "docs", "ref": project_id, "allowlist": ["docs/HANDOFF_*.md"]},
        {"id": "broker", "kind": "ledger", "ref": "state.sqlite", "quarantine": "quarantine/rejected"},
        {"id": "notes", "kind": "notes", "ref": project_id},
    ]
    return {
        "schema_version": 1,
        "display_name": "Switchboard",
        "profile": "switchboard",
        "workstreams": [{"id": workstream, "label": "Switchboard", "areas": list(SWITCHBOARD_AREAS)}],
        "sources": [{"workstream": workstream, "allowlist": [], **source} for source in sources],
    }


@dataclass(frozen=True)
class AtlasSource:
    id: str
    importer: str
    config: dict


@dataclass(frozen=True)
class AtlasProfile:
    project: str
    display_name: str
    areas: list[dict]
    sources: list[AtlasSource]


def _relative_path(root: Path, value: str) -> Path:
    relative = Path(value)
    if relative.anchor or ".." in relative.parts:
        raise ValueError("Atlas source paths must be relative to their configured root")
    return root / relative


def load_profile(
    project: str,
    home: Path,
    *,
    registry_file: Path | None = None,
    ledger_fallback: Callable[[str], str | None] | None = None,
) -> AtlasProfile | None:
    """Resolve one owning entry, optionally grouping other IDs via atlas.members.

    A git or docs ref names a registry entry. A notes ref names a member or
    'members'. Ledger refs and the optional quarantine path are broker-relative.
    A bare ledger name can use the existing map_config database location.
    """
    registry = project_resolver.load_registry(registry_file or registry_path(home / "code-graph"))
    canonical, _, _ = project_resolver.canonical_project(project, registry=registry)
    matches = []
    for owner, entry in registry.items():
        if not entry.atlas:
            continue
        block = entry.atlas
        extra = block.get("members", [])
        if not isinstance(extra, list) or not all(isinstance(item, str) and item in registry for item in extra):
            raise ValueError(f"Atlas members for {owner} must be registered project IDs")
        members = list(dict.fromkeys([owner, *extra]))
        if canonical in members or (not canonical and block["display_name"].casefold() == project.casefold()):
            matches.append((owner, block, members))
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("Project belongs to more than one Atlas profile")
    owner, block, members = matches[0]
    switchboard = block.get("profile") == "switchboard"
    areas = {}
    streams = {stream["id"]: stream for stream in block["workstreams"]}
    for stream in streams.values():
        for area in stream["areas"]:
            label, anchors = SWITCHBOARD_AREAS.get(area, (area, ())) if switchboard else (area, ())
            # Shared MCP symbols are explicit anchors. Assign mixed-file commits
            # using the dedicated files for each area where those exist.
            paths = sorted({anchor.split(":", 1)[0] for anchor in anchors} - {"agent_broker_mcp.py"})
            areas.setdefault(area, {"name": area, "description": label, "path_globs": paths,
                                    "entrypoints": list(anchors)})
    sources = []
    roots = [str(registry[member].root) for member in members]
    common = {"areas": list(areas.values()), "atlas_mode": True, "repo_roots": roots,
              "topic_areas": block.get("topic_areas", {})}
    for record in block["sources"]:
        kind, sid = record["kind"], record["id"]
        ref = record.get("ref")
        root = Path(record["root"]) if "root" in record else None
        allowlist = record["allowlist"]
        if kind in {"git", "docs"}:
            if root is None:
                if ref not in members:
                    raise ValueError(f"Atlas {kind} source {sid} must reference a member")
                root = registry[ref].root
            if not root.is_absolute():
                raise ValueError(f"Atlas {kind} source {sid} must have an absolute root")
            if kind == "git":
                branches = record.get("branches", ["HEAD"])
                if not isinstance(branches, list) or not all(isinstance(branch, str) and branch for branch in branches):
                    raise ValueError(f"Atlas git source {sid} branches must be a list of refs")
                git = {"repo": str(root), "branches": branches}
                sources.append(AtlasSource(sid, "git", {**common, "git": git, "include_globs": allowlist}))
            else:
                patterns = [str(_relative_path(root, pattern)) for pattern in allowlist]
                sources.append(AtlasSource(sid, "handoffs", {**common, "handoff_globs": patterns,
                                           "docs_root": root, "current_handoffs": switchboard}))
        elif kind == "ledger":
            db = root if root is not None else _relative_path(home, ref)
            if root is None and ledger_fallback and Path(ref).name == ref and not Path(ref).suffix:
                if location := ledger_fallback(owner):
                    db = Path(location)
            allowed = allowlist or members
            if any(member not in members for member in allowed):
                raise ValueError(f"Atlas ledger source {sid} allowlist must contain member IDs")
            sb = {"state_db": str(db), "canonical_projects": allowed}
            sources.append(AtlasSource(sid, "switchboard", {**common, "switchboard": sb, "registry": registry}))
            if quarantine := record.get("quarantine"):
                q_dir = str(_relative_path(home, quarantine))
                sources.append(AtlasSource(sid, "quarantine", {**common, "registry": registry,
                                           "switchboard": {**sb, "quarantine_dir": q_dir}}))
        elif kind == "notes":
            projects = members if ref == "members" else [ref or owner]
            projects = allowlist or projects
            if any(member not in members for member in projects):
                raise ValueError(f"Atlas notes source {sid} must reference members")
            sources.append(AtlasSource(sid, "notes", {**common, "switchboard": {"notes_projects": projects},
                                       "notes_root": root}))
        elif kind in SCAN_KINDS:
            stream = streams[record["workstream"]]
            area = scan_area(record, stream)
            areas.setdefault(area, {"name": area, "description": stream["label"],
                                    "path_globs": [], "entrypoints": []})
            sources.append(AtlasSource(sid, kind, {"root": root, "allowlist": allowlist,
                                       "workstream": stream["id"], "area": area, "atlas_mode": True}))
    return AtlasProfile(owner, block["display_name"], list(areas.values()), sources)


def file_revision(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


SCAN_MAX_FILES = 10_000
SCAN_MAX_BYTES = 64 * 1024 * 1024
SCAN_MAX_SECONDS = 5.0
MANIFEST_SAMPLE_SIZE = 12
_PRIVATE_NAMES = frozenset({".git", ".env", ".env.development", ".env.local", ".env.production",
                            ".credentials.json", "credentials.json", "id_ed25519", "id_rsa"})


class _RejectedEntry(OSError):
    pass


class _ScanOverflow(OSError):
    pass


@dataclass
class _ScanBudget:
    deadline: float
    entries: int = 0
    remaining_bytes: int = 0
    rejected: int = 0

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise _ScanOverflow("time")

    def entry(self):
        self.check_time()
        self.entries += 1
        if self.entries > SCAN_MAX_FILES:
            raise _ScanOverflow("files")

    def chunks(self, fd, before):
        if before.st_size > self.remaining_bytes:
            raise _ScanOverflow("bytes")
        read = 0
        while True:
            self.check_time()
            chunk = os.read(fd, min(128 * 1024, self.remaining_bytes + 1))
            if not chunk:
                break
            read += len(chunk)
            self.remaining_bytes -= len(chunk)
            if self.remaining_bytes < 0:
                raise _ScanOverflow("bytes")
            yield chunk
        after = os.fstat(fd)
        if after.st_nlink != 1 or (read, after.st_size, after.st_mtime_ns, after.st_ctime_ns) != (
            before.st_size, before.st_size, before.st_mtime_ns, before.st_ctime_ns
        ):
            raise OSError("File changed during scan")


if os.name == "nt":
    import ctypes as ct
    from ctypes import wintypes as wt
    import msvcrt

    # Open one component at a time relative to an already validated directory.
    # Win32 CreateFile has no directory-relative variant.
    class _UnicodeString(ct.Structure):
        _fields_ = [("length", wt.USHORT), ("maximum_length", wt.USHORT), ("buffer", wt.LPWSTR)]

    class _ObjectAttributes(ct.Structure):
        _fields_ = [("length", wt.ULONG), ("root", wt.HANDLE), ("name", ct.POINTER(_UnicodeString)),
                    ("attributes", wt.ULONG), ("security", ct.c_void_p), ("quality", ct.c_void_p)]

    class _IoStatus(ct.Structure):
        _fields_ = [("status", ct.c_void_p), ("information", ct.c_size_t)]

    _kernel32 = ct.WinDLL("kernel32", use_last_error=True)
    _ntdll = ct.WinDLL("ntdll")
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    _create_file.restype = wt.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = [wt.HANDLE]
    _nt_open = _ntdll.NtCreateFile
    _nt_open.argtypes = [ct.POINTER(wt.HANDLE), wt.ULONG, ct.POINTER(_ObjectAttributes), ct.POINTER(_IoStatus),
                         ct.c_void_p, wt.ULONG, wt.ULONG, wt.ULONG, wt.ULONG, ct.c_void_p, wt.ULONG]
    _nt_open.restype = wt.LONG
    _get_handle_info = _kernel32.GetFileInformationByHandleEx
    _get_handle_info.argtypes = [wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD]
    _get_handle_info.restype = wt.BOOL
    _nt_error = _ntdll.RtlNtStatusToDosError
    _nt_error.argtypes = [wt.LONG]
    _nt_error.restype = wt.ULONG

    def _open_scan_entry(name, parent):
        read_access = 0x100081  # SYNCHRONIZE | FILE_READ_ATTRIBUTES | FILE_READ_DATA
        share_read = 1  # Deny concurrent writes and deletion while the handle is held.
        if parent is None:
            handle = _create_file("\\\\?\\" + name, read_access, share_read, None, 3, 0x02200000, None)
            if handle == ct.c_void_p(-1).value:
                raise ct.WinError(ct.get_last_error())
        else:
            byte_length = len(name.encode("utf-16-le"))
            unicode_name = _UnicodeString(byte_length, byte_length + 2, name)
            attrs = _ObjectAttributes(ct.sizeof(_ObjectAttributes), msvcrt.get_osfhandle(parent),
                                      ct.pointer(unicode_name), 0x1000, None, None)  # OBJ_DONT_REPARSE
            result = wt.HANDLE()
            # FILE_OPEN, FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT.
            status = _nt_open(ct.byref(result), read_access, ct.byref(attrs), ct.byref(_IoStatus()),
                              None, 0, share_read, 1, 0x00200020, None, 0)
            if status < 0:
                error = _nt_error(status)
                if error in (681, 1920, 4390, 4392, 4393, 4394):
                    raise _RejectedEntry() from None
                raise ct.WinError(error)
            handle = result.value
        try:
            tag_info = (wt.DWORD * 2)()  # FILE_ATTRIBUTE_TAG_INFO
            if not _get_handle_info(handle, 9, tag_info, ct.sizeof(tag_info)):
                raise ct.WinError(ct.get_last_error())
            if tag_info[0] & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise _RejectedEntry()
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT)
        except BaseException:
            _close_handle(handle)
            raise

    def _scan_names(fd):
        # FILE_FULL_DIR_INFO, with a variable UTF-16 name at offset 68.
        handle = msvcrt.get_osfhandle(fd)
        buffer = ct.create_string_buffer(64 * 1024)
        info_class = 15  # FileFullDirectoryRestartInfo
        while _get_handle_info(handle, info_class, buffer, len(buffer)):
            info_class = 14  # FileFullDirectoryInfo
            offset = 0
            while True:
                next_offset = wt.DWORD.from_buffer(buffer, offset).value
                attrs = wt.DWORD.from_buffer(buffer, offset + 56).value
                name_bytes = wt.DWORD.from_buffer(buffer, offset + 60).value
                name = buffer[offset + 68:offset + 68 + name_bytes].decode("utf-16-le", errors="surrogatepass")
                if name not in (".", ".."):
                    yield name, bool(attrs & stat.FILE_ATTRIBUTE_DIRECTORY)
                if not next_offset:
                    break
                offset += next_offset
        if ct.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ct.WinError(ct.get_last_error())
else:
    def _open_scan_entry(name, parent):
        try:
            return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise _RejectedEntry() from None
            raise

    def _scan_names(fd):
        with os.scandir(fd) as entries:
            for entry in entries:
                # Enumeration is only a hint about which names to open.
                yield entry.name, entry.is_dir(follow_symlinks=False) or entry.is_symlink()


@contextmanager
def _scan_entry(name, parent=None):
    fd = _open_scan_entry(name, parent)
    try:
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
            yield fd, info
        else:
            raise _RejectedEntry()
    finally:
        os.close(fd)


@contextmanager
def _scan_root(root, budget):
    with ExitStack() as handles:
        parent = None
        for index, part in enumerate(root.parts):
            budget.check_time()
            if index and (not safe_scan_path(part) or part.casefold() in _PRIVATE_NAMES):
                raise _RejectedEntry()
            parent, info = handles.enter_context(_scan_entry(part, parent))
            if index < len(root.parts) - 1 and not stat.S_ISDIR(info.st_mode):
                raise _RejectedEntry()
        yield parent, info


def _scan_files(fd, matches, budget, prefix="", depth=0):
    if depth >= 64:
        raise _ScanOverflow("depth")
    for name, could_be_directory in _scan_names(fd):
        budget.entry()
        if not safe_scan_path(name) or name.casefold() in _PRIVATE_NAMES:
            budget.rejected += 1
            continue
        path = prefix + name
        if not could_be_directory and not matches(path):
            continue
        try:
            with _scan_entry(name, fd) as (child, info):
                if stat.S_ISDIR(info.st_mode):
                    yield from _scan_files(child, matches, budget, path + "/", depth + 1)
                elif matches(path):
                    yield child, info, path
        except _RejectedEntry:
            budget.rejected += 1


def _manifest_rows(fd, info, budget):
    # Producer inventories use {"files": [{"path": ..., "size": ..., "mtime_ns": ...}]}.
    # Listed paths are labels only. Never open them or retain other producer fields.
    try:
        inventory = json.loads(b"".join(budget.chunks(fd, info)))
        if not isinstance(inventory, dict) or not isinstance(inventory.get("files"), list):
            raise ValueError
        for row in inventory["files"]:
            budget.entry()
            path, size, mtime = row["path"], row["size"], row["mtime_ns"]
            if not isinstance(path, str) or not safe_scan_path(path):
                raise ValueError
            if type(size) is not int or type(mtime) is not int or not (0 <= size < 2**63 and 0 <= mtime < 2**63):
                raise ValueError
            yield path, size, mtime
    except (ValueError, TypeError, KeyError, RecursionError):
        raise OSError("Invalid producer manifest") from None


def _manifest_files(root_fd, allowlist, budget):
    for path in dict.fromkeys(allowlist):
        with ExitStack() as handles:
            fd = root_fd
            parts = path.replace("\\", "/").split("/")
            for index, part in enumerate(parts):
                budget.entry()
                if not safe_scan_path(part) or part.casefold() in _PRIVATE_NAMES:
                    raise _RejectedEntry()
                fd, info = handles.enter_context(_scan_entry(part, fd))
                if stat.S_ISDIR(info.st_mode) != (index < len(parts) - 1):
                    raise _RejectedEntry()
            yield fd, info, path


def _manifest_snapshot(files, budget):
    rows = {}
    found = False
    for fd, info, _ in files:
        found = True
        for path, size, mtime in _manifest_rows(fd, info, budget):
            if path in rows and rows[path] != (size, mtime):
                raise OSError("Conflicting producer manifest entries")
            rows[path] = size, mtime
    if not found:
        raise OSError("Producer manifest unavailable")
    revision = hashlib.sha256()
    total = newest = 0
    names = sorted(rows)
    for path in names:
        budget.check_time()
        size, mtime = rows[path]
        total += size
        newest = max(newest, mtime)
        revision.update(json.dumps((path, size, mtime), ensure_ascii=True).encode("ascii") + b"\n")
    sample = [path[:160] for path in names if not any(part.casefold() in _PRIVATE_NAMES for part in path.split("/"))]
    return {"file_count": len(rows), "total_bytes": total, "newest_mtime_ns": newest,
            "sample_names": sample[:MANIFEST_SAMPLE_SIZE],
            "revision": revision.hexdigest()}


def pin_scan(job: AtlasSource) -> dict:
    from project_map_import import _compile_glob

    root, allowlist = job.config["root"], job.config["allowlist"]
    patterns = [_compile_glob(pattern) for pattern in allowlist] if job.importer == "folder" else []

    def matches(path):
        return any(pattern.fullmatch(path) for pattern in patterns)

    budget = _ScanBudget(time.monotonic() + SCAN_MAX_SECONDS, remaining_bytes=SCAN_MAX_BYTES)
    snapshot, gap = None, None
    try:
        with _scan_root(root, budget) as (fd, info):
            if job.importer == "manifest":
                if stat.S_ISDIR(info.st_mode):
                    snapshot = _manifest_snapshot(_manifest_files(fd, allowlist, budget), budget)
                elif not allowlist or allowlist == [root.name]:
                    budget.entry()
                    snapshot = _manifest_snapshot([(fd, info, root.name)], budget)
                else:
                    raise _RejectedEntry()
            else:
                if not stat.S_ISDIR(info.st_mode):
                    raise _RejectedEntry()
                snapshot = {}
                files = _scan_files(fd, matches, budget) if allowlist else ()
                for child, file_info, path in files:
                    digest = hashlib.sha256()
                    for chunk in budget.chunks(child, file_info):
                        digest.update(chunk)
                    snapshot[path] = digest.hexdigest()
            budget.check_time()
    except _ScanOverflow as exc:
        gap = f"overflow:{exc}"
    except _RejectedEntry:
        gap = "rejected"
    except OSError:
        gap = "unavailable"
    return {"snapshot": None if gap else snapshot, "gap": gap, "rejected": budget.rejected}


def pin_handoffs(patterns: list[str], root: Path | None) -> tuple[list[tuple[Path, bytes]], list[str]]:
    files = {}
    errors = []
    if root is not None and not root.is_dir():
        return [], ["Atlas docs root is unavailable"]
    for pattern in patterns:
        for name in sorted(glob.glob(pattern, recursive=True)):
            path = Path(name)
            if root is not None and (path.suffix.lower() != ".md" or not path.resolve().is_relative_to(root.resolve())):
                continue
            if not path.is_file():
                continue
            key = path.resolve()
            if key not in files:
                try:
                    files[key] = (path, path.read_bytes())
                except OSError:
                    errors.append(f"Failed reading {path.name}")
    return list(files.values()), errors


_FAILURE_ROW = re.compile(r"^\s*\|\s*(F\d+)\s*\|((?:\\\||[^|])*)\|((?:\\\||[^|])*)\|\s*$")
_FAILURE_SECTION = re.compile(r"\bfailure register\b", re.IGNORECASE)


def failure_rows(heading: str, body: str):
    """Yield failure ID, behavior and disposition from a failure-register section."""
    if _FAILURE_SECTION.search(heading):
        for line in body.splitlines():
            match = _FAILURE_ROW.fullmatch(line)
            if match:
                row_id, behavior, disposition = match.groups()
                if behavior.strip() and disposition.strip():
                    yield row_id, behavior.strip().replace(r"\|", "|"), disposition.strip().replace(r"\|", "|")


@contextmanager
def pin_ledger(path: Path, request_tables: tuple[str, ...]):
    """Keep the high-water IDs and all row reads on one SQLite read snapshot."""
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        high_water = {}
        for table in (*request_tables, "consultations"):
            if table in tables:
                column = "id" if table == "consultations" else "rowid"
                high_water[table] = conn.execute(f"SELECT COALESCE(MAX({column}), 0) FROM {table}").fetchone()[0]
        yield conn, high_water
    finally:
        conn.close()


@dataclass(frozen=True)
class QuarantineRevision:
    date: str
    name: str
    output: bytes
    manifest: bytes | None
    files: tuple[str, ...]
    modified: float

    @property
    def digest(self) -> str:
        metadata = [file_revision(self.output), file_revision(self.manifest) if self.manifest is not None else None,
                    self.files, self.modified]
        return file_revision(json.dumps(metadata).encode("utf-8"))


def pin_quarantine(root: Path, file_limit: int) -> tuple[list[QuarantineRevision], list[str]]:
    if not root.is_dir():
        return [], [f"quarantine_dir not found: {root.name}"]
    result, errors = [], []
    for output in sorted(root.glob("*/*/structured_output.json")):
        bundle = output.parent
        try:
            manifest = bundle / "manifest.json"
            files = bundle / "files"
            result.append(QuarantineRevision(
                bundle.parent.name, bundle.name, output.read_bytes(),
                manifest.read_bytes() if manifest.is_file() else None,
                tuple(path.relative_to(files).as_posix() for path in sorted(files.rglob("*")) if path.is_file())[:file_limit],
                output.stat().st_mtime,
            ))
        except OSError:
            errors.append(f"Failed reading quarantine bundle {bundle.name}")
    return result, errors
