"""Refresh a project's local Atlas and publish one self-contained HTML page."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import glob
from itertools import groupby
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from typing import Callable, Iterable
from urllib.parse import urlencode

import project_atlas_claims as claims
import project_atlas_memory as atlas_memory
import project_atlas_sources as sources
from project_atlas_registry import (
    SCAN_KINDS,
    apply_profile,
    apply_profile_changes,
    load_registry,
    registry_path,
    remove_atlas_source,
)
import project_map_events as events
import project_map_export as exporter
import project_map_import as importer
import project_map_index as index
import project_resolver


LOCK_TIMEOUT = 30.0
_SOURCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_GENERATION = re.compile(rb'<script id="atlas-generation" type="application/json">(.*?)</script>')
_MESSAGES = {
    "timeout": "Refresh lock timed out.",
    "sources": "Some sources could not be refreshed.",
    "publish": "The updated page could not be published.",
    "refresh": "The refresh could not be completed.",
}


class AtlasError(ValueError):
    """The requested Atlas cannot be opened."""


def _source_name(job: sources.AtlasSource) -> str:
    return job.id if _SOURCE_NAME.fullmatch(job.id) else job.importer


def _source_names(jobs: Iterable[sources.AtlasSource]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(_source_name(job) for job in jobs))


class _Deferred(Exception):
    def __init__(self, reason: str, jobs: list[sources.AtlasSource]) -> None:
        self.reason = reason
        self.sources = _source_names(jobs)


@dataclass(frozen=True)
class AtlasResult:
    path: Path
    published: bool = False
    reason: str | None = None
    outstanding: tuple[str, ...] = ()

    @property
    def url(self) -> str:
        url = self.path.absolute().as_uri()
        if self.reason:
            url += "#" + urlencode({"atlas": self.reason, "sources": ",".join(self.outstanding)})
        return url


@dataclass(frozen=True)
class AtlasBatchItem:
    project: str
    status: str
    url: str | None = None
    outstanding: tuple[str, ...] = ()
    reason: str | None = None


def _registry_file(home: Path | None) -> Path:
    resolved = events._resolve_home(home)
    return registry_path(
        resolved / "code-graph" if not os.environ.get("AGENT_BROKER_CODE_GRAPH_HOME") else None
    )


def _single_line(text: str) -> str:
    return " ".join(part.strip() for part in str(text).splitlines() if part.strip())


def _map_config(project: str, home: Path) -> dict:
    path = events._resolve_project_dir(project, home) / "map_config.json"
    return importer.load_config(path if path.is_file() else {})


def _map_jobs(config: dict) -> list[sources.AtlasSource]:
    sb = config["switchboard"]
    enabled = {
        "areas": config["areas"], "git": config.get("git"), "handoffs": config["handoff_globs"],
        "switchboard": sb.get("state_db"), "quarantine": sb.get("quarantine_dir"),
        "notes": sb.get("notes_projects"),
    }
    return [sources.AtlasSource(kind, kind, config) for kind, value in enabled.items() if value]


def _handoff_root(pattern: str) -> Path:
    parts = Path(pattern).parts
    first_pattern = next((i for i, part in enumerate(parts) if glob.has_magic(part)), len(parts) - 1)
    return Path(*parts[:first_pattern])


def _job_roots(job: sources.AtlasSource, home: Path) -> list[Path]:
    config, kind = job.config, job.importer
    if kind == "git":
        return [Path(config["git"]["repo"])]
    if kind == "handoffs":
        root = config.get("docs_root")
        return [root] if root is not None else [_handoff_root(pattern) for pattern in config["handoff_globs"]]
    sb = config["switchboard"]
    if kind == "notes":
        return [events._resolve_project_dir(name, config.get("notes_root") or home)
                for name in sb["notes_projects"]]
    return [Path(sb["state_db" if kind == "switchboard" else "quarantine_dir"])]


def _extra_jobs(profile: sources.AtlasProfile, jobs: list[sources.AtlasSource],
                home: Path) -> list[sources.AtlasSource]:
    seen = {(job.importer, root.resolve()) for job in jobs if job.importer != "areas"
            for root in _job_roots(job, home)}
    extra = []
    for job in profile.sources:
        if job.importer in SCAN_KINDS:
            # Different registry sources can scope the same root independently.
            extra.append(job)
            continue
        keys = [(job.importer, root.resolve()) for root in _job_roots(job, home)]
        if all(key in seen for key in keys):
            continue
        if job.importer == "notes":
            sb = job.config["switchboard"]
            projects = [name for name, key in zip(sb["notes_projects"], keys) if key not in seen]
            job = sources.AtlasSource(job.id, job.importer, {
                **job.config, "switchboard": {**sb, "notes_projects": projects},
            })
        seen.update(keys)
        extra.append(job)
    return extra


def _target(name: str, home: Path) -> tuple[str, str, Path, list[sources.AtlasSource], dict, bool]:
    registry_file = _registry_file(home)
    profile = sources.load_profile(
        name, home, registry_file=registry_file,
        ledger_fallback=lambda owner: _map_config(owner, home)["switchboard"].get("state_db"),
    )
    if profile is not None:
        project, display = profile.project, profile.display_name
    else:
        registry = project_resolver.load_registry(registry_file)
        canonical, reason, _ = project_resolver.canonical_project(name, registry=registry)
        if reason == "ambiguous":
            raise AtlasError("Project matches more than one registry entry.")
        project = canonical or name.lower()
        project_dir = events._resolve_project_dir(project, home)
        if canonical is None and not (project_dir / "map_config.json").is_file():
            raise AtlasError("No Atlas profile or map_config.json found for this project.")
        display = (registry[canonical].label or project) if canonical else project

    store = events._resolve_project_dir(project, home)
    map_path = store / "map_config.json"
    has_map_config = map_path.is_file()
    config = importer.load_config(map_path if has_map_config else {})
    jobs = _map_jobs(config)
    if profile is not None:
        if has_map_config:
            extra = _extra_jobs(profile, jobs, home)
            # Map cursors are separate from profile cursors even when an Atlas ID
            # happens to equal the legacy importer name.
            extra_keys = {_job_key(job) for job in extra}
            jobs = [sources.AtlasSource(f"map-config:{job.id}", job.importer, job.config)
                    if _job_key(job) in extra_keys else job for job in jobs]
            mapped_areas = {area["name"] for area in config["areas"]}
            areas = [area for area in profile.areas if area["name"] not in mapped_areas]
            if areas:
                extra.append(sources.AtlasSource("atlas-areas", "areas", {"areas": areas, "atlas_mode": True}))
            jobs.extend(extra)
        else:
            jobs = [sources.AtlasSource("areas", "areas", {"areas": profile.areas, "atlas_mode": True}),
                    *profile.sources]

    display = display.strip()
    page = _atlas_page_path(store, display)
    order = (*importer.ALL_SOURCES, "folder", "manifest")
    jobs.sort(key=lambda job: order.index(job.importer))
    return project, display, page, jobs, config, profile is not None


def _atlas_page_path(store: Path, display: str) -> Path:
    name = display.strip()
    if not name or name in {".", ".."} or re.search(r'[<>:"/\\|?*\x00-\x1f]', name):
        raise AtlasError("Atlas display name cannot be used as a page filename.")
    return store / "atlas" / f"{name} Project.html"


@contextmanager
def _project_lock(path: Path, timeout: float):
    """The OS releases the lock on process exit, including forced termination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with path.open("a+b") as lock:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError from None
                time.sleep(min(0.05, remaining))
            else:
                yield
                return


def _job_key(job: sources.AtlasSource) -> str:
    return f"{job.importer}:{job.id}"


def _pin(job: sources.AtlasSource, home: Path, stack: ExitStack):
    if job.importer in SCAN_KINDS:
        return sources.pin_scan(job)
    if job.importer == "notes":
        root = job.config.get("notes_root")
        if root is not None and not root.is_dir():
            raise OSError("Notes root unavailable")
    if job.importer == "handoffs" and job.config.get("docs_root") is None:
        # Legacy globs have no explicit root. Check their fixed directory
        # prefix so a disconnected drive can't look like an empty glob.
        for pattern in job.config["handoff_globs"]:
            if not _handoff_root(pattern).is_dir():
                raise OSError("Handoff root unavailable")
    pin, errors = importer._pin_job(job, home, None, stack)
    if job.importer != "switchboard" and pin is not None:
        _, pin_errors = pin
        errors = [*errors, *pin_errors]
    if errors:
        raise OSError("Source revision unavailable")
    return pin


def _digest(value) -> str:
    return sources.file_revision(json.dumps(value, sort_keys=True, default=str).encode("utf-8"))


def _revision(job: sources.AtlasSource, pin, cursor: dict) -> str:
    kind = job.importer
    config = {key: value for key, value in job.config.items() if key != "registry"}
    if kind == "switchboard":
        conn, high_water = pin
        # Pending requests can finish in place, with no change to the rowid.
        finished = {}
        for table, _ in importer._request_tables(config):
            saved = cursor.get("switchboard", {}).get(table)
            if table in high_water and isinstance(saved, dict):
                pending = saved.get("open_rowids", [])
                completed = [
                    rowid for rowid in pending
                    if conn.execute(
                        f"SELECT 1 FROM {table} WHERE rowid = ? AND completed_at IS NOT NULL AND completed_at != ''",
                        (rowid,),
                    ).fetchone()
                ]
                if completed:
                    finished[table] = completed
        captured = (high_water, finished)
    elif kind == "handoffs":
        captured = {str(path): sources.file_revision(data) for path, data in pin[0]}
    elif kind == "notes":
        captured = {member: sources.file_revision(data) for member, data in pin[0].items()}
    elif kind == "quarantine":
        captured = [(bundle.date, bundle.name, bundle.digest) for bundle in pin[0]]
    else:
        captured = pin
    return _digest((config, captured))


def _checkpoint_stamp(checkpoint: Path) -> tuple | None:
    try:
        stat = checkpoint.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_size


def _cursor(job: sources.AtlasSource, state: dict) -> dict:
    return state.get("atlas", {}).get(job.id, {}) if job.config.get("atlas_mode") else state


def _capture(jobs: list[sources.AtlasSource], home: Path, state: dict, stack: ExitStack):
    pins, revisions = {}, {}
    for job in jobs:
        key = _job_key(job)
        try:
            pin = _pin(job, home, stack)
            revision = _revision(job, pin, _cursor(job, state))
        except (OSError, sqlite3.Error):
            continue
        pins[key] = pin
        revisions[key] = revision
    return pins, revisions


def _scan_events(key: str, job: sources.AtlasSource, previous: dict, current: dict):
    workstream, area = current["placement"]
    base = {"source": job.id, "workstream": workstream}
    snapshot = current["snapshot"]
    placement_changed = previous.get("placement") != current["placement"]
    gap = current["gap"]
    rejected = current["rejected"]
    if (gap or rejected) and (gap, rejected, current["placement"]) != (
        previous.get("gap"), previous.get("rejected"), previous.get("capture_placement")
    ):
        reason = gap or "rejected entries"
        yield "capture.gap", {"source": job.id, "reason": reason, "count": rejected}, area
    if snapshot is None:
        return
    old = previous.get("snapshot")
    if job.importer == "manifest":
        if old != snapshot or placement_changed:
            payload = {k: v for k, v in snapshot.items() if k != "revision"}
            yield "manifest.summary", {**base, **payload, "item_id": _digest(key)}, area
        return
    old = old or {}
    for path in sorted(old.keys() | snapshot.keys()):
        if old.get(path) == snapshot.get(path) and not placement_changed:
            continue
        change = "deleted" if path not in snapshot else "added" if path not in old else "edited"
        yield "folder.file", {**base, "item_id": _digest((key, path)), "path": path, "change": change}, area


def _ingest_scans(project: str, home: Path, checkpoint: Path, jobs: list[sources.AtlasSource],
                  state: dict, pins: dict) -> None:
    scans = state.get("_atlas_scans", {})
    writer, seen = None, None
    for job in jobs:
        if job.importer not in SCAN_KINDS:
            continue
        key = _job_key(job)
        previous = scans.get(key, {})
        current = {**pins[key], "placement": [job.config["workstream"], job.config["area"]]}
        if previous.get("pending") is None and previous.get("capture") == _digest(current):
            continue
        state["_atlas_scans"] = scans
        # Finish a staged capture even if the filesystem has changed since a
        # failed append. Otherwise a partial add may survive without its delete.
        for staged in (previous.get("pending"), current):
            if staged is None or previous.get("capture") == _digest(staged):
                continue
            scans[key] = {**previous, "pending": staged}
            importer._save_state(checkpoint, state)
            serial = previous.get("serial", 0) + 1
            for kind, payload, area in _scan_events(key, job, previous, staged):
                if writer is None:
                    writer = events.EventWriter(project=project, home=home, host="atlas-scan")
                    seen = importer._load_existing_event_ids(project, home)
                event_id = importer.make_event_id("atlas-scan", key, serial, kind, payload.get("item_id"))
                importer._emit_if_new(writer, seen, event_id=event_id, event_type=kind,
                                      payload=payload, refs={"area": area})
            previous = {k: v for k, v in previous.items() if k != "pending"}
            previous.update(serial=serial, capture=_digest(staged), gap=staged["gap"],
                            rejected=staged["rejected"], capture_placement=staged["placement"])
            if staged["snapshot"] is not None:
                previous.update(snapshot=staged["snapshot"], placement=staged["placement"])
            scans[key] = previous
            importer._save_state(checkpoint, state)


def _ingest(project: str, home: Path, checkpoint: Path, jobs: list[sources.AtlasSource],
            state: dict, pins: dict, revisions: dict) -> tuple[list[sources.AtlasSource], dict]:
    previous = state.get("_atlas_revisions", {})
    changed = [
        job for job in jobs
        if job.importer not in SCAN_KINDS
        and _job_key(job) in revisions
        and previous.get(_job_key(job)) != revisions[_job_key(job)]
    ]
    if not changed:
        return [], state

    # Seed Atlas's own cursor from the legacy checkpoint on first use.
    if not checkpoint.exists() and state:
        importer._save_state(checkpoint, state)
    failed = []
    for atlas_mode, group in groupby(changed, key=lambda job: bool(job.config.get("atlas_mode"))):
        batch = list(group)
        results = importer._import_jobs(project, home, batch, [(pins[_job_key(job)], []) for job in batch],
                                        checkpoint, atlas_mode, None)
        failed.extend(job for job in batch if results[job.importer]["errors"])
    state = importer._load_state(checkpoint)
    for job in changed:
        key = _job_key(job)
        if job in failed:
            revisions.pop(key)
        elif job.importer == "switchboard":
            revisions[key] = _revision(job, pins[key], _cursor(job, state))
    state = {**state, "_atlas_revisions": revisions}
    importer._save_state(checkpoint, state)
    return failed, state


def _record_source_gaps(
    project: str,
    home: Path,
    checkpoint: Path,
    jobs: list[sources.AtlasSource],
    state: dict,
    unavailable: list[sources.AtlasSource],
) -> dict:
    gaps = dict(state.get("_atlas_source_gaps") or {})
    unavailable_keys = {_job_key(job) for job in unavailable}
    writer, seen = None, None
    dirty = False
    for job in jobs:
        if job.importer in SCAN_KINDS:
            continue
        key = _job_key(job)
        prev = gaps.get(key, {})
        if key in unavailable_keys:
            if prev.get("active") != "unavailable":
                serial = prev.get("serial", 0) + 1
                if writer is None:
                    writer = events.EventWriter(project=project, home=home, host="atlas")
                    seen = importer._load_existing_event_ids(project, home)
                event_id = importer.make_event_id("atlas-gap", key, serial)
                importer._emit_if_new(
                    writer,
                    seen,
                    event_id=event_id,
                    event_type="capture.gap",
                    payload={"source": _source_name(job), "reason": "unavailable", "count": 0},
                )
                gaps[key] = {"serial": serial, "active": "unavailable"}
                dirty = True
        elif prev.get("active") is not None:
            gaps[key] = {"serial": prev.get("serial", 0), "active": None}
            dirty = True
    if dirty:
        state = {**state, "_atlas_source_gaps": gaps}
        importer._save_state(checkpoint, state)
    return state


def _published_generation(page: Path) -> dict:
    try:
        with page.open("rb") as stream:
            marker = _GENERATION.search(stream.read(64 * 1024))
        generation = json.loads(marker[1]) if marker else {}
        return generation if isinstance(generation, dict) and isinstance(generation.get("sources"), dict) else {}
    except (OSError, ValueError):
        return {}


def _outstanding(
    jobs: list[sources.AtlasSource],
    revisions: dict,
    generation: dict,
    extra: tuple[str, ...] = (),
) -> list[sources.AtlasSource]:
    published = generation.get("sources", {})
    extra_set = set(extra)
    return [
        job for job in jobs
        if _job_key(job) not in revisions
        or published.get(_job_key(job)) != revisions[_job_key(job)]
        or _source_name(job) in extra_set
    ]


def _remove_stage(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _publish(
    project: str,
    display: str,
    page: Path,
    conn: sqlite3.Connection,
    config: dict,
    generation: dict,
    jobs: list[sources.AtlasSource] | tuple[sources.AtlasSource, ...] = (),
    home: Path | None = None,
) -> None:
    page.parent.mkdir(parents=True, exist_ok=True)
    resolved_home = home
    if resolved_home is None:
        if page.parent.name == "atlas" and page.parent.parent.parent.name == "projects":
            resolved_home = page.parent.parent.parent.parent
        else:
            resolved_home = events._resolve_home(None)
    md_path = page.with_name("ATLAS.md")
    md_content = atlas_memory.render_atlas_markdown(
        project,
        conn,
        display_name=display,
        generation=generation,
        jobs=jobs,
        config=config,
        home=resolved_home,
    )
    with tempfile.NamedTemporaryFile(dir=page.parent, prefix=".atlas-stage-", suffix=".tmp", delete=False) as stage:
        temp = Path(stage.name)
    with tempfile.NamedTemporaryFile(dir=page.parent, prefix=".atlas-stage-", suffix=".tmp", delete=False) as md_stage:
        md_temp = Path(md_stage.name)
    try:
        exporter.write_viewer(
            project, temp, title=f"{display} Project", connection=conn, atlas_generation=generation,
            demo_aliases=config.get("demo_aliases"), hide_terms=config.get("hide_terms"),
        )
        with temp.open("rb+") as stage:
            os.fsync(stage.fileno())
        md_temp.write_text(md_content, encoding="utf-8", newline="\n")
        with md_temp.open("rb+") as md_stage:
            os.fsync(md_stage.fileno())
        os.replace(temp, page)
        os.replace(md_temp, md_path)
    finally:
        _remove_stage(temp)
        _remove_stage(md_temp)


def _refresh(
    project: str,
    display: str,
    page: Path,
    jobs: list[sources.AtlasSource],
    config: dict,
    home: Path,
    revisions: dict,
    last: dict,
    outstanding: tuple[str, ...] = (),
) -> AtlasResult:
    notes_digest = atlas_memory.notes_revision(project, home=home)
    with closing(index.open_projection(project, home=home)) as conn:
        conn.execute("BEGIN")
        db_generation = conn.execute("SELECT value FROM meta WHERE key = 'generation'").fetchone()[0]
        event_revision = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM events").fetchone()[0]
        revision = _digest((db_generation, event_revision, revisions, config.get("hide_terms"), notes_digest, outstanding))
        reason = "sources" if outstanding else None
        if last.get("revision") == revision and page.with_name("ATLAS.md").is_file():
            return AtlasResult(page, published=False, reason=reason, outstanding=outstanding)
        generation = {
            "revision": revision,
            "sources": revisions,
            "db_generation": db_generation,
            "event_revision": event_revision,
        }
        if outstanding:
            generation["outstanding_sources"] = list(outstanding)
        try:
            _publish(project, display, page, conn, config, generation, jobs, home)
        except OSError:
            raise _Deferred("publish", _outstanding(jobs, revisions, last, outstanding)) from None
    return AtlasResult(page, published=True, reason=reason, outstanding=outstanding)


def refresh_atlas(name: str, *, home: Path | None = None, lock_timeout: float = LOCK_TIMEOUT) -> AtlasResult:
    """Capture source revisions, then publish after earlier opens have finished."""
    home = events._resolve_home(home)
    project, display, page, jobs, config, _ = _target(name.strip(), home)
    checkpoint = page.parent / "import_state.json"
    legacy_checkpoint = importer._state_file_path(project, home)
    pins, revisions = {}, {}
    try:
        with ExitStack() as capture:
            stamp = _checkpoint_stamp(checkpoint)
            state = importer._load_state(legacy_checkpoint if stamp is None else checkpoint)
            pins, revisions = _capture(jobs, home, state, capture)
            with _project_lock(page.parent / "refresh.lock", lock_timeout):
                latest = _checkpoint_stamp(checkpoint)
                if latest != stamp:
                    # Another open advanced the cursors. A fresh capture keeps
                    # this waiter from replaying an older pin over that work.
                    capture.close()
                    state = importer._load_state(checkpoint)
                    pins, revisions = _capture(jobs, home, state, capture)
                last = _published_generation(page)
                _ingest_scans(project, home, checkpoint, jobs, state, pins)
                for stage in page.parent.glob(".atlas-stage-*.tmp"):
                    _remove_stage(stage)
                _, state = _ingest(project, home, checkpoint, jobs, state, pins, revisions)
                capture.close()
                unavailable_non_scan = [
                    job for job in jobs
                    if job.importer not in SCAN_KINDS and _job_key(job) not in revisions
                ]
                state = _record_source_gaps(project, home, checkpoint, jobs, state, unavailable_non_scan)
                unavailable_scans = [
                    job for job in jobs
                    if job.importer in SCAN_KINDS
                    and pins[_job_key(job)]["gap"] in {"unavailable", "rejected"}
                ]
                unavailable_keys = {_job_key(job) for job in (*unavailable_non_scan, *unavailable_scans)}
                outstanding = _source_names(job for job in jobs if _job_key(job) in unavailable_keys)
                return _refresh(
                    project, display, page, jobs, config, home, revisions, last, outstanding=outstanding
                )
    except TimeoutError:
        scan_gaps = _source_names(
            job for job in jobs
            if job.importer in SCAN_KINDS
            and pins.get(_job_key(job), {}).get("gap") in {"unavailable", "rejected"}
        )
        deferred = _Deferred("timeout", _outstanding(jobs, revisions, _published_generation(page), scan_gaps))
    except _Deferred as exc:
        deferred = exc
    except (OSError, sqlite3.Error):
        deferred = _Deferred("refresh", jobs)

    if not page.is_file():
        pending = f" Outstanding sources: {', '.join(deferred.sources)}." if deferred.sources else ""
        raise AtlasError(f"No previous Atlas page is available. {_MESSAGES[deferred.reason]}{pending}")
    return AtlasResult(page, reason=deferred.reason, outstanding=deferred.sources)


def measure_refresh(name: str, *, home: Path | None = None) -> dict[str, float]:
    """Measure first publication and the incremental refresh on unchanged inputs."""
    home = events._resolve_home(home)
    _, _, page, _, _, _ = _target(name.strip(), home)
    if page.exists():
        raise AtlasError("Cold timing requires a fresh Atlas output directory.")
    timings = {}
    for label in ("cold_seconds", "incremental_seconds"):
        start = time.perf_counter()
        result = refresh_atlas(name, home=home)
        if result.reason:
            raise AtlasError(_MESSAGES[result.reason])
        timings[label] = time.perf_counter() - start
    return timings


def list_atlases(*, home: Path | None = None) -> list[dict[str, object]]:
    """Return metadata for every registered Atlas without refreshing or publishing."""
    resolved_home = events._resolve_home(home)
    raw_registry = load_registry(_registry_file(resolved_home))
    items: list[dict[str, object]] = []
    for project_id, entry in raw_registry.items():
        if not isinstance(entry, dict) or "atlas" not in entry:
            continue
        display = entry["atlas"]["display_name"].strip()
        store = events._resolve_project_dir(project_id, resolved_home)
        page = _atlas_page_path(store, display)
        try:
            st = page.stat()
            exists = stat.S_ISREG(st.st_mode)
        except OSError:
            st = None
            exists = False
        updated_at = (
            datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            if exists and st is not None
            else None
        )
        root = entry.get("root")
        items.append(
            {
                "id": project_id,
                "name": display,
                "root": root if isinstance(root, str) else None,
                "html_path": str(page),
                "exists": exists,
                "updated_at": updated_at,
            }
        )
    return items


def refresh_all(*, home: Path | None = None, lock_timeout: float = LOCK_TIMEOUT) -> list[AtlasBatchItem]:
    """Refresh every registered Atlas sequentially, respecting each per-project lock."""
    resolved_home = events._resolve_home(home)
    raw_registry = load_registry(_registry_file(resolved_home))
    project_ids = [
        project_id
        for project_id, entry in raw_registry.items()
        if isinstance(entry, dict) and "atlas" in entry
    ]
    items: list[AtlasBatchItem] = []
    for project_id in project_ids:
        try:
            result = refresh_atlas(project_id, home=resolved_home, lock_timeout=lock_timeout)
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
            items.append(
                AtlasBatchItem(
                    project=project_id,
                    status="failed",
                    reason=_single_line(str(exc) or type(exc).__name__),
                )
            )
            continue
        if result.reason is None:
            items.append(AtlasBatchItem(project=project_id, status="ok", url=result.url))
        elif result.reason == "sources":
            items.append(
                AtlasBatchItem(
                    project=project_id,
                    status="partial",
                    url=result.url,
                    outstanding=result.outstanding,
                )
            )
        else:
            pending = f" Outstanding sources: {', '.join(result.outstanding)}." if result.outstanding else ""
            items.append(
                AtlasBatchItem(
                    project=project_id,
                    status="failed",
                    url=result.url,
                    outstanding=result.outstanding,
                    reason=_single_line(f"{_MESSAGES[result.reason]}{pending}"),
                )
            )
    return items


def open_in_default_browser(url: str) -> None:
    if os.name == "nt":
        os.startfile(url)
    else:
        command = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.run([command, url], check=True, stdin=subprocess.DEVNULL)


def _resolve_claim_project(name: str, home: Path) -> str:
    raw = name.strip()
    if not raw:
        raise AtlasError("Project name must not be empty.")
    registry_file = _registry_file(home)
    profile = sources.load_profile(
        raw,
        home,
        registry_file=registry_file,
        ledger_fallback=lambda owner: _map_config(owner, home)["switchboard"].get("state_db"),
    )
    if profile is not None:
        return profile.project
    registry = project_resolver.load_registry(registry_file)
    canonical, reason, _ = project_resolver.canonical_project(raw, registry=registry)
    if reason == "ambiguous":
        raise AtlasError("Project matches more than one registry entry.")
    project = canonical or raw.lower()
    events.project_notes.validate_project_id(project)
    return project


def correct_claim(
    name: str,
    claim_id: str,
    *,
    workflow_state: str,
    reason: str,
    verify: bool = False,
    evidence: str | None = None,
    home: Path | None = None,
    _owner_token: object | None = None,
) -> dict:
    """Supersede an existing claim as owner and append the corrected replacement claim."""
    if os.environ.get("AGENT_BROKER_CHILD") == "1" or _owner_token is not events._OWNER_TOKEN:
        raise AtlasError("Owner corrections are only permitted from the local CLI.")

    resolved_home = events._resolve_home(home)
    project = _resolve_claim_project(name, resolved_home)

    clean_id = claim_id[6:] if claim_id.startswith("claim:") else claim_id
    clean_id = clean_id.strip()
    if not clean_id:
        raise AtlasError("Claim id must not be empty.")

    existing = index.get_claim(project, clean_id, home=resolved_home, catch_up=True)
    if existing is None:
        raise AtlasError(f"Claim not found: {claim_id}")
    if existing["verification_state"] == "superseded" or not existing["is_current"]:
        raise AtlasError(
            f"Claim {clean_id} is already superseded by {existing.get('superseded_by') or 'another claim'}."
        )

    old_claim = {
        "id": existing["id"],
        "subject": existing["subject"],
        "kind": existing["kind"],
        "workflow_state": existing["workflow_state"],
        "verification_state": existing["verification_state"],
        "actor": existing["actor"],
        "time": existing["time"],
        "source_revision": existing["source_revision"],
        "anchor": existing["anchor"],
        "reason": existing["reason"],
    }
    if existing.get("supersedes"):
        old_claim["supersedes"] = existing["supersedes"]
    if existing.get("evidence"):
        old_claim["evidence"] = existing["evidence"]

    new_vstate = "verified" if verify else "pending"
    superseded_payload, new_claim = claims.supersede_claim(
        old_claim,
        reason=reason,
        actor="owner",
        workflow_state=workflow_state,
        verification_state=new_vstate,
        evidence=evidence,
        _owner_token=events._OWNER_TOKEN,
    )

    preserved_refs = {
        k: v
        for k, v in (existing.get("event_refs") or {}).items()
        if k not in {"claim", "target_event"}
    }
    sup_refs = {**preserved_refs, "claim": existing["id"]}
    if existing.get("event_id"):
        sup_refs["target_event"] = existing["event_id"]
    new_refs = {**preserved_refs, "claim": new_claim["id"]}

    writer = events.EventWriter(project=project, home=resolved_home, host="atlas-cli")
    actor_meta = {"host": "atlas-cli", "author": "owner"}
    sup_res = writer.append(
        type="claim.superseded",
        payload=superseded_payload,
        refs=sup_refs,
        actor=actor_meta,
        trust="verified" if verify else "machine",
        ts=new_claim["time"],
        _owner_token=events._OWNER_TOKEN,
    )
    rec_res = writer.append(
        type="claim.recorded",
        payload=new_claim,
        refs=new_refs,
        actor=actor_meta,
        causes=[sup_res["id"]],
        trust="verified" if verify else "pending",
        ts=new_claim["time"],
        _owner_token=events._OWNER_TOKEN,
    )
    index.catch_up(project, home=resolved_home)
    return {
        "project": project,
        "superseded": existing["id"],
        "claim": new_claim,
        "superseded_event_id": sup_res["id"],
        "recorded_event_id": rec_res["id"],
    }


def _resolve_atlas_owner(name: str, home: Path | None) -> str:
    raw = name.strip()
    if not raw:
        raise AtlasError("Project name must not be empty.")
    resolved_home = events._resolve_home(home)
    reg_file = _registry_file(resolved_home)
    raw_registry = load_registry(reg_file)
    entry = raw_registry.get(raw)
    if isinstance(entry, dict) and "atlas" in entry:
        return raw
    profile = sources.load_profile(
        raw,
        resolved_home,
        registry_file=reg_file,
        ledger_fallback=lambda owner: _map_config(owner, resolved_home)["switchboard"].get("state_db"),
    )
    if profile is not None:
        return profile.project
    if raw in raw_registry:
        return raw
    raise AtlasError(f"No Atlas configuration found for project {raw!r}.")


def main(
    argv: list[str] | None = None,
    *,
    opener: Callable[[str], None] | None = None,
    allow_owner: bool | None = None,
    home: Path | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="agent-switchboard atlas")
    commands = parser.add_subparsers(dest="command", required=True)
    list_cmd = commands.add_parser("list", help="List registered project Atlases")
    list_cmd.add_argument("--json", action="store_true", help="Emit JSON array")
    open_cmd = commands.add_parser("open", help="Refresh and open the Atlas")
    open_cmd.add_argument("project")
    open_cmd.add_argument("--no-browser", action="store_true")
    refresh_cmd = commands.add_parser("refresh", help="Refresh the Atlas and print its URL")
    refresh_cmd.add_argument("project", nargs="?")
    refresh_cmd.add_argument("--all", action="store_true", help="Refresh every registered Atlas")
    profile_cmd = commands.add_parser("profile", help="Manage local Atlas profiles")
    profile_commands = profile_cmd.add_subparsers(dest="profile_command", required=True)
    apply_cmd = profile_commands.add_parser(
        "apply", help="Merge or replace a local JSON profile in the registry"
    )
    apply_cmd.add_argument("path", type=Path)
    apply_cmd.add_argument(
        "--replace",
        action="store_true",
        help="Replace the project's whole atlas block instead of merging",
    )
    apply_cmd.add_argument("--dry-run", action="store_true")
    source_cmd = commands.add_parser("source", help="Manage registered Atlas sources")
    source_commands = source_cmd.add_subparsers(dest="source_command", required=True)
    remove_cmd = source_commands.add_parser("remove", help="Remove one source from a project's Atlas")
    remove_cmd.add_argument("project")
    remove_cmd.add_argument("source_id")
    remove_cmd.add_argument("--dry-run", action="store_true")
    correct_cmd = commands.add_parser("correct", help="Supersede an Atlas claim as owner")
    correct_cmd.add_argument("project")
    correct_cmd.add_argument("claim_id")
    correct_cmd.add_argument("--state", required=True, choices=sorted(claims.WORKFLOW_STATES))
    correct_cmd.add_argument("--reason", required=True)
    correct_cmd.add_argument("--verify", action="store_true")
    correct_cmd.add_argument("--evidence", default=None)
    options = parser.parse_args(argv)
    if options.command == "refresh":
        if options.all and options.project is not None:
            parser.error("argument --all: not allowed with argument project")
        if not options.all and options.project is None:
            parser.error("the following arguments are required: project or --all")
    try:
        if options.command == "list":
            items = list_atlases(home=home)
            if options.json:
                print(json.dumps(items, ensure_ascii=True))
            elif not items:
                print("no atlases registered")
            else:
                for item in items:
                    status = "yes" if item["exists"] else "no"
                    print(f"{item['id']} | exists={status} | {item['html_path']}")
            return 0
        if options.command == "profile":
            reg_file = _registry_file(home) if home is not None else None
            project, profile, added, removed = apply_profile_changes(
                options.path,
                dry_run=options.dry_run,
                replace=options.replace,
                registry_file=reg_file,
            )
            workstreams = ", ".join(stream["id"] for stream in profile["workstreams"]) or "none"
            counts = Counter(source["kind"] for source in profile["sources"])
            kinds = ", ".join(f"{kind}={count}" for kind, count in sorted(counts.items())) or "none"
            if options.replace:
                action = "Would replace" if options.dry_run else "Replaced"
                added_text = ", ".join(added) or "none"
                removed_text = ", ".join(removed) or "none"
                print(
                    f"{action} {project} ({profile['display_name']}) | workstreams: {workstreams} | "
                    f"sources: {sum(counts.values())} ({kinds}) | added: {added_text} | removed: {removed_text}"
                )
            else:
                action = "Would apply" if options.dry_run else "Applied"
                print(
                    f"{action} {project} ({profile['display_name']}) | workstreams: {workstreams} | "
                    f"sources: {sum(counts.values())} ({kinds})"
                )
            return 0
        if options.command == "source":
            reg_file = _registry_file(home) if home is not None else None
            target_project = _resolve_atlas_owner(options.project, home)
            outcome = remove_atlas_source(
                target_project,
                options.source_id,
                path=reg_file,
                dry_run=options.dry_run,
                backup=True,
            )
            removed_src = outcome["removed"]
            action = "Would remove" if options.dry_run else "Removed"
            print(
                f"{action} source {removed_src['id']} ({removed_src['kind']}, "
                f"workstream={removed_src['workstream']}) from {outcome['project']} "
                f"({outcome['display_name']}) | remaining sources: {outcome['remaining']}"
            )
            return 0
        if options.command == "refresh" and options.all:
            items = refresh_all(home=home)
            for item in items:
                if item.status == "ok":
                    print(f"{item.project}: ok | {item.url}")
                elif item.status == "partial":
                    outstanding = ", ".join(item.outstanding) or "none"
                    print(f"{item.project}: partial | outstanding: {outstanding} | {item.url}")
                else:
                    print(f"{item.project}: failed | {item.reason}")
            return int(any(item.status == "failed" for item in items))
        if options.command == "correct":
            owner_allowed = (os.environ.get("AGENT_BROKER_CHILD") != "1") if allow_owner is None else (
                bool(allow_owner) and os.environ.get("AGENT_BROKER_CHILD") != "1"
            )
            if not owner_allowed:
                raise AtlasError("Owner corrections are only permitted from the local CLI.")
            result = correct_claim(
                options.project,
                options.claim_id,
                workflow_state=options.state,
                reason=options.reason,
                verify=options.verify,
                evidence=options.evidence,
                home=home,
                _owner_token=events._OWNER_TOKEN,
            )
            new_claim = result["claim"]
            print(
                f"Corrected {result['project']} {result['superseded']} -> {new_claim['id']} "
                f"({new_claim['workflow_state']}, {new_claim['verification_state']})"
            )
            return 0
        result = refresh_atlas(options.project, home=home)
        if result.reason == "sources":
            pending = f" Outstanding sources: {', '.join(result.outstanding)}." if result.outstanding else ""
            print(f"PARTIAL: {_MESSAGES[result.reason]}{pending}", file=sys.stderr)
        elif result.reason:
            pending = f" Outstanding sources: {', '.join(result.outstanding)}." if result.outstanding else ""
            print(f"Using previous Atlas. {_MESSAGES[result.reason]}{pending}", file=sys.stderr)
        if options.command == "open" and not options.no_browser and opener is not None:
            opener(result.url)
        else:
            print(result.url)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        print(f"Atlas: {exc}", file=sys.stderr)
        return 1
    return int(options.command == "refresh" and result.reason not in (None, "sources"))
