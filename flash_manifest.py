"""Manifest-based staging for Flash worker packages.

WHY THIS EXISTS
---------------
The previous design derived the worker's world from a DIRECTORY: implementation
packages staged the smallest common ancestor of ``allowed_files``, and plan
packages staged the entire project root. On a real workspace that is fatal --
a one-file read package against a 1.4 GB project was refused with "package root
... is too large to stage safely" before the worker ever started. The scope
primitive was wrong: a package is a set of FILES, not a tree that happens to
contain them.

Here the manifest IS the scope. Nothing is ever walked. Every path is declared,
canonicalised and hashed up front, and the disposable tree contains exactly the
declared files.

WHAT THIS DOES *NOT* DO
-----------------------
This is ISOLATION, not containment, and the receipt must say so. ``agy`` only
grants tool access under a skip-permissions flag, so the worker runs as the
owner's Windows user with command execution: absolute paths, the profile, the
registry and the network stay reachable no matter what this module stages.
Staging bounds ACCIDENTS (a stray relative write, a botched rewrite); it is not
a security boundary and no field here may claim one. Paths outside the manifest
are reported as ``not_watched`` -- never as "unchanged", which would be a claim
this module cannot support.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import atomic_io

# Writes stay at the historical Flash bound: a package the brain cannot describe
# in five files is a package the brain has not finished decomposing. Read context
# is allowed to be wider because reading is cheap, and undeclared reading is the
# behaviour that made workers wander in the first place.
MANIFEST_MAX_WRITES = 5
MANIFEST_MAX_CREATES = 5
MANIFEST_MAX_READ_CONTEXT = 20
MANIFEST_MAX_FILES = 25
MANIFEST_MAX_BYTES = 8 * 1024 * 1024

REPO_MAX_FILE_BYTES = 5 * 1024 * 1024
REPO_MAX_FILES = 5000
REPO_MAX_TOTAL_BYTES = 200 * 1024 * 1024
REPO_GIT_TIMEOUT_SECONDS = 30
REPO_EXCLUDED_DIR_SEGMENTS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".tox",
        "build",
        "dist",
    }
)
_REPO_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx")
_REPO_SECRET_PREFIXES = ("id_rsa", "id_ed25519", "known_hosts")
_REPO_SECRET_SUBSTRINGS = ("credential", "secret", "token")
_GIT_C_ESCAPES = {
    "a": ord("\a"),
    "b": ord("\b"),
    "f": ord("\f"),
    "n": ord("\n"),
    "r": ord("\r"),
    "t": ord("\t"),
    "v": ord("\v"),
    "\\": ord("\\"),
    '"': ord('"'),
}
_WINDOWS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

_DRIVE_PREFIX_LEN = 2  # "C:" -- the only legitimate colon in a Windows path


class ManifestRejection(Exception):
    """A refusal the brain can act on without a second round trip.

    A bare "too large" string forced the brain to guess which limit it hit and
    re-scope blind. Every refusal here names the cap, the measurement, the
    threshold, what scope produced it, and the concrete next move.
    """

    def __init__(
        self,
        cap_id: str,
        measured: Any,
        threshold: Any,
        scope: str,
        why_selected: str,
        rescope_hint: str,
    ) -> None:
        self.cap_id = cap_id
        self.measured = measured
        self.threshold = threshold
        self.scope = scope
        self.why_selected = why_selected
        self.rescope_hint = rescope_hint
        super().__init__(self.message())

    def message(self) -> str:
        return (
            f"{self.cap_id}: measured {self.measured}, limit {self.threshold} "
            f"(scope: {self.scope}). {self.why_selected} {self.rescope_hint}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "cap_id": self.cap_id,
            "measured": self.measured,
            "threshold": self.threshold,
            "scope": self.scope,
            "why_selected": self.why_selected,
            "rescope_hint": self.rescope_hint,
        }


def is_reparse_point(path: Path) -> bool:
    """True for symlinks, junctions and every other reparse point.

    Anything unclassifiable counts as one: refusing an ordinary file is
    recoverable, following a link out of the manifest is not.
    """
    try:
        st = path.lstat()
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def file_digest(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _reject(cap_id: str, raw: Any, why: str, hint: str) -> ManifestRejection:
    return ManifestRejection(
        cap_id=cap_id,
        measured=raw,
        threshold="n/a",
        scope="manifest path",
        why_selected=why,
        rescope_hint=hint,
    )


def canonical_path(raw: str, workspace_root: Path) -> Path:
    """Resolve one declared path, or refuse it.

    Every refusal below is a way a declared path could reach data the package
    never named -- which is the whole point of declaring paths in the first place.
    """
    # Leading whitespace and surrounding quotes are cosmetic and get removed.
    # TRAILING whitespace deliberately does not: Win32 strips a trailing space or
    # dot when it opens the file, so "a.py " and "a.py" are the same file with
    # different spellings. Normalising that here would let a declared path carry a
    # digest for one name and be written under another, which is exactly the alias
    # this check exists to catch -- so it is refused loudly instead.
    text = str(raw or "").lstrip()
    quote = chr(34)
    if len(text) >= 2 and text.startswith(quote) and text.endswith(quote):
        text = text[1:-1].lstrip()
    if not text:
        raise _reject(
            "manifest.path.empty",
            raw,
            "An empty path was declared.",
            "Remove it, or name a real file.",
        )

    # Device and UNC namespaces sidestep normalisation entirely, so a later
    # containment check would compare two spellings of different things.
    if text.startswith("\\\\") or text.startswith("//"):
        raise _reject(
            "manifest.path.unc_or_device",
            text,
            "UNC and device paths bypass path normalisation.",
            "Declare a local path under the workspace root.",
        )

    # Alternate data streams: "file.txt:hidden" reads and writes bytes that the
    # digest of "file.txt" never covers.
    tail = text[_DRIVE_PREFIX_LEN:] if len(text) > _DRIVE_PREFIX_LEN and text[1:2] == ":" else text
    if ":" in tail:
        raise _reject(
            "manifest.path.alternate_data_stream",
            text,
            "Alternate data streams are not covered by the file digest.",
            "Declare the plain file path.",
        )

    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = Path(workspace_root) / candidate

    # Trailing dots and spaces are stripped by the Win32 layer, so "a.py " and
    # "a.py" name one file but compare unequal -- an allowlist bypass.
    for part in candidate.parts:
        if part in (".", ".."):
            continue
        if part.endswith(":\\") or part.endswith(":/"):
            continue
        if part != part.rstrip() or part.endswith("."):
            raise _reject(
                "manifest.path.trailing_dot_or_space",
                text,
                "Windows silently strips trailing dots and spaces, so this aliases another path.",
                "Declare the exact file name.",
            )

    try:
        resolved = Path(os.path.normpath(str(candidate))).absolute()
    except (OSError, ValueError) as exc:
        raise _reject(
            "manifest.path.unresolvable",
            text,
            f"Path could not be normalised: {exc}",
            "Declare an absolute local path.",
        )

    try:
        root_resolved = Path(os.path.normpath(str(workspace_root))).absolute()
    except (OSError, ValueError):
        root_resolved = Path(workspace_root)

    # Traversal: the manifest may only describe files inside the workspace it
    # declared. Anything else is a package reaching outside its own scope.
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        raise _reject(
            "manifest.path.escapes_workspace",
            str(resolved),
            f"Path resolves outside the declared workspace_root ({root_resolved}).",
            "Declare a path inside the workspace, or set workspace_root to the tree you mean.",
        )

    # A reparse point ANYWHERE in the chain redirects the real read or write, so
    # checking only the leaf would miss a junctioned parent directory.
    probe = resolved
    while True:
        if probe.exists() or probe.is_symlink():
            if is_reparse_point(probe):
                raise _reject(
                    "manifest.path.reparse_point",
                    str(probe),
                    "A symlink, junction or reparse point in this path redirects the real target.",
                    "Declare the physical path.",
                )
        if probe.parent == probe or probe == root_resolved:
            break
        probe = probe.parent
    return resolved


@dataclass
class StagedPackage:
    """The disposable tree, plus everything needed to judge what came back."""

    root: Path
    workspace_root: Path
    baseline: dict[str, str] = field(default_factory=dict)
    write_targets: dict[str, Path] = field(default_factory=dict)
    create_targets: dict[str, Path] = field(default_factory=dict)
    read_only: set[str] = field(default_factory=set)
    staged_bytes: int = 0
    containment_mode: str = "snapshot"
    repo_files: set[str] = field(default_factory=set)
    repo_staging: dict[str, Any] | None = None

    def staged_path(self, rel: str) -> Path:
        return self.root / rel

    def path_map(self) -> dict[str, str]:
        """Real path -> staged path, for telling the worker where to work."""
        mapping: dict[str, str] = {}
        for rel, real in list(self.write_targets.items()) + list(self.create_targets.items()):
            mapping[str(real)] = str(self.staged_path(rel))
        for rel in sorted(self.read_only):
            mapping[str(self.workspace_root / rel)] = str(self.staged_path(rel))
        return mapping


def build_manifest(
    package: dict[str, Any],
    project_root: str,
    implementation_mode: bool,
) -> dict[str, Any]:
    """Turn a work-package envelope into a validated, canonical manifest."""
    workspace_raw = package.get("workspace_root") or project_root
    workspace_root = Path(os.path.normpath(str(workspace_raw))).absolute()

    # `allowed_files` is the legacy spelling and maps ONLY to writes. Silently
    # merging it with the new fields would let two envelopes disagree about what
    # the package may touch, so a genuine conflict is refused rather than guessed.
    legacy = [str(x) for x in (package.get("allowed_files") or [])]
    writes_raw = [str(x) for x in (package.get("allowed_writes") or [])]
    if legacy and writes_raw and sorted(set(legacy)) != sorted(set(writes_raw)):
        raise ManifestRejection(
            cap_id="manifest.fields.conflict",
            measured=f"allowed_files={sorted(set(legacy))} vs allowed_writes={sorted(set(writes_raw))}",
            threshold="identical sets",
            scope="envelope",
            why_selected="allowed_files is the legacy alias for allowed_writes, and the two disagree.",
            rescope_hint="Send allowed_writes only, or make the two lists identical.",
        )
    if not writes_raw:
        writes_raw = legacy

    creates_raw = [str(x) for x in (package.get("allowed_creates") or [])]
    context_raw = [str(x) for x in (package.get("read_context") or [])]

    if not implementation_mode:
        # A read package writes nothing, so whatever it declared as writable is
        # really just context. Legacy plan callers pass `allowed_files` to mean
        # "the files this question is about"; treating that as a write allowlist
        # would refuse the package over a change it never intended to make, and a
        # create target could not be staged at all because it does not yet exist.
        context_raw = list(dict.fromkeys(context_raw + writes_raw))
        writes_raw = []
        creates_raw = []

    for label, values, cap in (
        ("allowed_writes", writes_raw, MANIFEST_MAX_WRITES),
        ("allowed_creates", creates_raw, MANIFEST_MAX_CREATES),
        ("read_context", context_raw, MANIFEST_MAX_READ_CONTEXT),
    ):
        if len(values) > cap:
            raise ManifestRejection(
                cap_id=f"manifest.{label}.count",
                measured=len(values),
                threshold=cap,
                scope=label,
                why_selected=f"{label} exceeds the per-field bound.",
                rescope_hint=f"Split this into packages of at most {cap} {label} entries each.",
            )

    writes = [canonical_path(p, workspace_root) for p in writes_raw]
    creates = [canonical_path(p, workspace_root) for p in creates_raw]
    context = [canonical_path(p, workspace_root) for p in context_raw]

    # NTFS is case-insensitive: two spellings differing only by case name one
    # file, so they would collide on write-back and apply the wrong content.
    seen: dict[str, str] = {}
    for label, group in (
        ("allowed_writes", writes),
        ("allowed_creates", creates),
        ("read_context", context),
    ):
        for item in group:
            key = str(item).casefold()
            if key in seen:
                raise ManifestRejection(
                    cap_id="manifest.path.collision",
                    measured=str(item),
                    threshold="one field per path",
                    scope=f"{seen[key]} and {label}",
                    why_selected="The same path (case-insensitively) appears twice; write-back could not tell which rule applies.",
                    rescope_hint="Declare each path exactly once, in one field.",
                )
            seen[key] = label

    for item in writes:
        if not item.is_file():
            raise ManifestRejection(
                cap_id="manifest.allowed_writes.missing",
                measured=str(item),
                threshold="existing file",
                scope="allowed_writes",
                why_selected="allowed_writes names a file that does not exist.",
                rescope_hint="Use allowed_creates for a file the worker must create.",
            )
    for item in creates:
        if item.exists():
            raise ManifestRejection(
                cap_id="manifest.allowed_creates.exists",
                measured=str(item),
                threshold="absent path",
                scope="allowed_creates",
                why_selected="allowed_creates names a path that already exists.",
                rescope_hint="Move it to allowed_writes to edit the existing file.",
            )
    for item in context:
        if not item.is_file():
            raise ManifestRejection(
                cap_id="manifest.read_context.missing",
                measured=str(item),
                threshold="existing file",
                scope="read_context",
                why_selected="read_context names a file that does not exist.",
                rescope_hint="Remove it, or correct the path.",
            )

    if implementation_mode and not writes and not creates:
        raise ManifestRejection(
            cap_id="manifest.implementation.empty",
            measured=0,
            threshold="1-5 writes or creates",
            scope="envelope",
            why_selected="An implementation package declared nothing it may change.",
            rescope_hint="Declare allowed_writes (existing files) or allowed_creates (new files).",
        )

    total_files = len(writes) + len(creates) + len(context)
    if total_files > MANIFEST_MAX_FILES:
        raise ManifestRejection(
            cap_id="manifest.total.count",
            measured=total_files,
            threshold=MANIFEST_MAX_FILES,
            scope="allowed_writes + allowed_creates + read_context",
            why_selected="The manifest names more files than one bounded package should carry.",
            rescope_hint="Split the package; keep each one answerable from a handful of files.",
        )

    total_bytes = 0
    for item in writes + context:
        try:
            total_bytes += item.stat().st_size
        except OSError:
            continue
    if total_bytes > MANIFEST_MAX_BYTES:
        raise ManifestRejection(
            cap_id="manifest.total.bytes",
            measured=total_bytes,
            threshold=MANIFEST_MAX_BYTES,
            scope="staged file contents",
            why_selected="The declared files are larger than one package can carry.",
            rescope_hint="Name fewer or smaller files; a package should be answerable from a bounded excerpt.",
        )

    manifest: dict[str, Any] = {
        "workspace_root": workspace_root,
        "writes": writes,
        "creates": creates,
        "read_context": context,
        "files": total_files,
        "bytes": total_bytes,
    }
    if package.get("stage_repo"):
        manifest["stage_repo"] = True
    return manifest


def _unquote_git_path(raw: str) -> str:
    """Decode git's C-style quoted output paths when core.quotePath quotes bytes."""
    if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
        return raw
    inner = raw[1:-1]
    out = bytearray()
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch != "\\":
            out.extend(ch.encode("utf-8"))
            i += 1
            continue
        i += 1
        if i >= n:
            out.append(ord("\\"))
            break
        esc = inner[i]
        if esc in _GIT_C_ESCAPES:
            out.append(_GIT_C_ESCAPES[esc])
            i += 1
        elif esc in "01234567" and i + 2 < n and all(c in "01234567" for c in inner[i : i + 3]):
            out.append(int(inner[i : i + 3], 8))
            i += 3
        else:
            out.extend(esc.encode("utf-8"))
            i += 1
    return out.decode("utf-8", errors="replace")


def _is_secret_like_name(name: str) -> bool:
    """True for secret-like filenames (case-insensitive) excluded from repo staging."""
    low = name.lower()
    if low == ".env" or low.startswith(".env."):
        return True
    if low.endswith(_REPO_SECRET_SUFFIXES):
        return True
    if low.startswith(_REPO_SECRET_PREFIXES):
        return True
    return any(marker in low for marker in _REPO_SECRET_SUBSTRINGS)


def _is_excluded_repo_path(rel: str) -> bool:
    """True when a repo-relative path hits an excluded dir segment or secret name."""
    parts = [p for p in rel.split("/") if p]
    if not parts:
        return True
    if any(part.lower() in REPO_EXCLUDED_DIR_SEGMENTS for part in parts):
        return True
    return _is_secret_like_name(parts[-1])


def _find_reparse_in_rel(workspace_root: Path, rel: str) -> str | None:
    """Return the first symlink/junction/reparse segment inside workspace_root, or None."""
    probe = workspace_root
    parts = [p for p in rel.split("/") if p]
    for idx, part in enumerate(parts):
        probe = probe / part
        try:
            probe.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            return "/".join(parts[: idx + 1])
        if is_reparse_point(probe):
            return "/".join(parts[: idx + 1])
    return None


def _list_repo_files(workspace_root: Path) -> tuple[list[str] | None, str | None]:
    """List tracked and untracked-non-ignored files via git ls-files."""
    if not workspace_root.is_dir():
        return None, "workspace root is not a directory"
    try:
        proc = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=str(workspace_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=REPO_GIT_TIMEOUT_SECONDS,
            check=False,
            shell=False,
            creationflags=_WINDOWS_NO_WINDOW,
        )
    except FileNotFoundError:
        return None, "git executable not found"
    except subprocess.TimeoutExpired:
        return None, "git ls-files timed out"
    except OSError as exc:
        return None, f"git execution failed ({exc})"
    if proc.returncode != 0:
        stderr = " ".join((proc.stderr or "").split())
        if "not a git repository" in stderr.lower():
            return None, "not a git repository"
        detail = f": {stderr[:160]}" if stderr else ""
        return None, f"git ls-files failed with code {proc.returncode}{detail}"
    seen: set[str] = set()
    files: list[str] = []
    for raw_line in (proc.stdout or "").splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        rel = _unquote_git_path(line).replace("\\", "/").strip("/")
        if not rel or rel in seen:
            continue
        seen.add(rel)
        files.append(rel)
    return files, None


def _repo_staging_unavailable(
    reason: str,
    *,
    excluded_count: int = 0,
    skipped_links: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "enabled": False,
        "files": 0,
        "bytes": 0,
        "excluded_count": excluded_count,
        "skipped_links": sorted(set(skipped_links or [])),
        "caveat": f"repo_staging_unavailable: {reason}; repo tests could not run in the sandbox",
    }


def _stage_repo_tree(staged: StagedPackage) -> None:
    """Populate ``staged`` with a filtered read-only copy of git-known repo files.

    Manifest files already staged take precedence. Falls back to manifest-only
    with a structured caveat when git is unavailable or caps are exceeded.
    """
    workspace_root = staged.workspace_root
    git_files, git_error = _list_repo_files(workspace_root)
    if git_error is not None or git_files is None:
        staged.repo_staging = _repo_staging_unavailable(git_error or "git unavailable")
        return

    manifest_rels_cf = {
        rel.casefold()
        for rel in (set(staged.write_targets) | set(staged.create_targets) | set(staged.read_only))
    }
    excluded_count = 0
    skipped_links: list[str] = []
    skipped_link_set: set[str] = set()
    candidates: list[tuple[str, Path]] = []
    total_files = len(staged.baseline)
    total_bytes = staged.staged_bytes

    for rel in git_files:
        parts = [p for p in rel.split("/") if p]
        if not parts or rel.startswith("/") or ".." in parts or ":" in parts[0]:
            excluded_count += 1
            continue
        if rel.casefold() in manifest_rels_cf:
            continue
        if _is_excluded_repo_path(rel):
            excluded_count += 1
            continue
        link_rel = _find_reparse_in_rel(workspace_root, rel)
        if link_rel is not None:
            if link_rel not in skipped_link_set:
                skipped_link_set.add(link_rel)
                skipped_links.append(link_rel)
            continue
        src = workspace_root.joinpath(*parts)
        try:
            st = src.lstat()
        except OSError:
            excluded_count += 1
            continue
        if not stat.S_ISREG(st.st_mode):
            excluded_count += 1
            continue
        size = int(st.st_size)
        if size > REPO_MAX_FILE_BYTES:
            excluded_count += 1
            continue
        total_files += 1
        total_bytes += size
        if total_files > REPO_MAX_FILES or total_bytes > REPO_MAX_TOTAL_BYTES:
            staged.repo_staging = _repo_staging_unavailable(
                "caps exceeded",
                excluded_count=excluded_count,
                skipped_links=skipped_links,
            )
            return
        candidates.append((rel, src))

    for rel, src in candidates:
        destination = staged.root.joinpath(*rel.split("/"))
        try:
            if is_reparse_point(src):
                if rel not in skipped_link_set:
                    skipped_link_set.add(rel)
                    skipped_links.append(rel)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, destination, follow_symlinks=False)
            if is_reparse_point(destination):
                try:
                    destination.unlink()
                except OSError:
                    pass
                if rel not in skipped_link_set:
                    skipped_link_set.add(rel)
                    skipped_links.append(rel)
                continue
            digest = file_digest(destination)
            if digest is None:
                try:
                    destination.unlink()
                except OSError:
                    pass
                excluded_count += 1
                continue
            staged_size = int(destination.stat().st_size)
        except OSError:
            try:
                if destination.exists() or destination.is_symlink():
                    destination.unlink()
            except OSError:
                pass
            excluded_count += 1
            continue
        staged.baseline[rel] = digest
        staged.repo_files.add(rel)
        staged.staged_bytes += staged_size

    staged.repo_staging = {
        "enabled": True,
        "files": len(staged.baseline),
        "bytes": staged.staged_bytes,
        "excluded_count": excluded_count,
        "skipped_links": sorted(skipped_links),
        "caveat": None,
    }


def stage(
    manifest: dict[str, Any],
    containment_mode: str = "snapshot",
    stage_repo: bool | None = None,
) -> StagedPackage:
    """Copy exactly the declared files into a disposable tree."""
    workspace_root: Path = manifest["workspace_root"]
    staging = Path(tempfile.mkdtemp(prefix="flash-manifest-"))
    staged = StagedPackage(
        root=staging,
        workspace_root=workspace_root,
        containment_mode=containment_mode,
    )
    try:
        for real in manifest["writes"]:
            rel = real.relative_to(workspace_root).as_posix()
            staged.write_targets[rel] = real
            destination = staging / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(real, destination)
            digest = file_digest(destination)
            if digest is None:
                raise ManifestRejection(
                    cap_id="manifest.stage.unreadable",
                    measured=str(real),
                    threshold="readable file",
                    scope="allowed_writes",
                    why_selected="The file could not be read while staging.",
                    rescope_hint="Check the path and permissions, then resend.",
                )
            staged.baseline[rel] = digest
            staged.staged_bytes += destination.stat().st_size

        for real in manifest["creates"]:
            rel = real.relative_to(workspace_root).as_posix()
            staged.create_targets[rel] = real
            # Creates are never copied -- they must be absent. Only the parent
            # is made, so the worker can write there without a mkdir of its own.
            (staging / rel).parent.mkdir(parents=True, exist_ok=True)

        for real in manifest["read_context"]:
            rel = real.relative_to(workspace_root).as_posix()
            destination = staging / rel
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(real, destination)
            digest = file_digest(destination)
            if digest is None:
                raise ManifestRejection(
                    cap_id="manifest.stage.unreadable",
                    measured=str(real),
                    threshold="readable file",
                    scope="read_context",
                    why_selected="The file could not be read while staging.",
                    rescope_hint="Check the path and permissions, then resend.",
                )
            staged.baseline[rel] = digest
            staged.read_only.add(rel)
            staged.staged_bytes += destination.stat().st_size

        use_repo = bool(manifest.get("stage_repo", False)) if stage_repo is None else bool(stage_repo)
        if use_repo:
            _stage_repo_tree(staged)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return staged


_CACHE_BYTECODE_SUFFIXES = (".pyc", ".pyo")


def _is_cache_artifact_path(rel: str) -> bool:
    """True only for interpreter/test-runner cache spellings.

    ``*.pyc`` / ``*.pyo`` under a directory named ``__pycache__``, or anything
    under a ``.pytest_cache`` directory. Deliberately narrow: this is a path
    SHAPE test only; the caller still requires the entry to be a regular,
    newly created or modified file that no declaration or baseline mentions.
    """
    parts = rel.split("/")
    parents = parts[:-1]
    if ".pytest_cache" in parents:
        return True
    return "__pycache__" in parents and parts[-1].lower().endswith(_CACHE_BYTECODE_SUFFIXES)


def _detect_text_eol(data: bytes) -> str | None:
    """Return 'crlf', 'lf', 'none', or 'mixed' for valid non-NUL UTF-8 bytes; None if binary/non-UTF-8."""
    if b"\x00" in data:
        return None
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    without_crlf = data.replace(b"\r\n", b"")
    crlf_count = data.count(b"\r\n")
    bare_lf_count = without_crlf.count(b"\n")
    bare_cr_count = without_crlf.count(b"\r")
    if bare_cr_count > 0 or (crlf_count > 0 and bare_lf_count > 0):
        return "mixed"
    if crlf_count > 0:
        return "crlf"
    if bare_lf_count > 0:
        return "lf"
    return "none"


def _restore_staged_line_endings(staged: StagedPackage) -> None:
    """Restore pure CRLF/LF line endings on modified declared write targets."""
    for rel, real_path in staged.write_targets.items():
        staged_path = staged.staged_path(rel)
        if is_reparse_point(staged_path) or not staged_path.is_file():
            continue
        if is_reparse_point(real_path) or not real_path.is_file():
            continue
        if rel in staged.baseline:
            if file_digest(staged_path) == staged.baseline[rel]:
                continue
            if file_digest(real_path) != staged.baseline[rel]:
                continue
        try:
            orig_bytes = real_path.read_bytes()
            staged_bytes = staged_path.read_bytes()
        except OSError:
            continue
        if orig_bytes == staged_bytes:
            continue
        orig_eol = _detect_text_eol(orig_bytes)
        staged_eol = _detect_text_eol(staged_bytes)
        if orig_eol == "crlf" and staged_eol == "lf":
            new_bytes = staged_bytes.replace(b"\n", b"\r\n")
        elif orig_eol == "lf" and staged_eol == "crlf":
            new_bytes = staged_bytes.replace(b"\r\n", b"\n")
        else:
            continue
        if new_bytes != staged_bytes:
            try:
                staged_path.write_bytes(new_bytes)
            except OSError:
                continue


def collect_changes(staged: StagedPackage) -> dict[str, Any]:
    """Diff the ENTIRE staging tree against the copy-time baseline.

    Scanning only the declared paths would miss the interesting case: a worker
    that created or rewrote something it never mentioned. The staging tree is
    small by construction, so a full walk here is cheap and total.

    Interpreter and test-runner cache files (see ``_is_cache_artifact_path``)
    are the one exception: a worker that runs the tests always leaves them, they
    are never applied, and counting them as undeclared rejected otherwise-good
    packages. They are listed under ``ignored_cache`` rather than silently
    dropped, and a link planted among them is still refused.
    """
    _restore_staged_line_endings(staged)
    present: dict[str, str] = {}
    ignored_cache: list[str] = []
    declared = set(staged.write_targets) | set(staged.create_targets)
    for dirpath, dirnames, filenames in os.walk(staged.root):
        for name in dirnames:
            # os.walk does not descend into a directory link, so a junction or
            # symlinked directory would otherwise never be looked at. EVERY
            # directory link anywhere in staging is flagged and refused.
            dir_path = Path(dirpath) / name
            if is_reparse_point(dir_path):
                present[dir_path.relative_to(staged.root).as_posix()] = "__reparse__"
        for name in filenames:
            path = Path(dirpath) / name
            rel = path.relative_to(staged.root).as_posix()
            if is_reparse_point(path):
                # The worker planted a link where a file belonged; write-back
                # would follow it straight out of the staging tree.
                present[rel] = "__reparse__"
                continue
            if (
                _is_cache_artifact_path(rel)
                and rel not in staged.baseline
                and rel not in declared
            ):
                ignored_cache.append(rel)
                continue
            digest = file_digest(path)
            present[rel] = digest or "__unreadable__"

    declared_writes = set(staged.write_targets)
    declared_creates = set(staged.create_targets)

    modified: list[str] = []
    created: list[str] = []
    deleted: list[str] = []
    for rel, digest in present.items():
        if rel in staged.baseline:
            if digest != staged.baseline[rel]:
                modified.append(rel)
        else:
            created.append(rel)
    for rel in staged.baseline:
        if rel not in present:
            deleted.append(rel)

    undeclared = sorted(
        [r for r in modified if r not in declared_writes]
        + [r for r in created if r not in declared_creates]
    )
    return {
        "modified": sorted(modified),
        "created": sorted(created),
        "deleted": sorted(deleted),
        "undeclared": undeclared,
        "read_context_modified": sorted(r for r in modified if r in staged.read_only),
        "reparse_planted": sorted(r for r, d in present.items() if d == "__reparse__"),
        "unreadable": sorted(r for r, d in present.items() if d == "__unreadable__"),
        "ignored_cache": sorted(ignored_cache),
    }


def planned_targets(staged: StagedPackage, changes: dict[str, Any]) -> list[tuple[str, Path, Path]]:
    """(rel, staged source, real target) for every declared change to write back."""
    planned: list[tuple[str, Path, Path]] = []
    for rel in changes["modified"]:
        if rel in staged.write_targets:
            planned.append((rel, staged.staged_path(rel), staged.write_targets[rel]))
    for rel in changes["created"]:
        if rel in staged.create_targets:
            planned.append((rel, staged.staged_path(rel), staged.create_targets[rel]))
    return planned


def _restore_bytes(target: Path, data: bytes) -> None:
    temp = target.with_name(target.name + ".flash-rollback.tmp")
    try:
        temp.write_bytes(data)
        atomic_io._replace_with_retry(temp, target)
    finally:
        try:
            temp.unlink()
        except OSError:
            pass


def _remove_created(target: Path) -> None:
    target.unlink()


def scope_refusals(changes: dict[str, Any]) -> list[str]:
    """Return refusal reasons for any out-of-scope mutation detected in ``changes``."""
    refusals: list[str] = []
    if changes["undeclared"]:
        refusals.append(f"undeclared changes in staging: {changes['undeclared']}")
    if changes["deleted"]:
        refusals.append(f"deletions are not supported: {changes['deleted']}")
    if changes["read_context_modified"]:
        refusals.append(f"read_context was modified: {changes['read_context_modified']}")
    if changes["reparse_planted"]:
        refusals.append(f"reparse points planted: {changes['reparse_planted']}")
    if changes["unreadable"]:
        refusals.append(f"unreadable staged files: {changes['unreadable']}")
    return refusals


def apply_changes(staged: StagedPackage, changes: dict[str, Any]) -> dict[str, Any]:
    """Write declared changes back, or nothing at all.

    All-or-nothing on purpose. A partial application leaves the real tree in a
    state neither the worker nor the brain described, and "a failure applies
    nothing" is the only rule that stays true under every refusal below.

    Each file is replaced atomically, but the SET is not atomic on a real
    filesystem, so the pre-write content of every target is captured first. A
    failure part-way stops the loop and restores every file already written:
    ``rolled_back: true`` when that restored everything, otherwise
    ``rollback_incomplete: true`` with ``affected_files`` (and ``applied``) naming
    what is still changed. A caller must treat any non-empty ``applied`` as a
    committed write regardless of ``refused``.
    """
    refusals = scope_refusals(changes)

    planned = planned_targets(staged, changes)

    # Re-check every precondition against the REAL tree as late as possible.
    # Between staging and now the owner's editor may have saved the same file,
    # and a create target may have appeared; both would be destroyed by a blind
    # copy, and neither is recoverable from a hash.
    conflicted: list[str] = []
    for rel, _source, target in planned:
        if rel in staged.write_targets:
            current = file_digest(target)
            if current is None or current != staged.baseline.get(rel):
                conflicted.append(str(target))
        elif target.exists():
            conflicted.append(str(target))
    if conflicted:
        refusals.append(f"real files changed underneath the package: {conflicted}")

    # Capture the pre-write content BEFORE the first write; if it cannot be
    # read there is no safe rollback, so refuse while nothing has changed.
    originals: dict[Path, bytes | None] = {}
    if not refusals:
        for rel, _source, target in planned:
            if rel in staged.write_targets:
                try:
                    originals[target] = target.read_bytes()
                except OSError as exc:
                    refusals.append(f"cannot capture rollback baseline for {target}: {exc}")
            else:
                originals[target] = None

    if refusals:
        return {
            "applied": [],
            "refused": True,
            "reasons": refusals,
            "integrity": "indeterminate" if changes["undeclared"] else "verified",
        }

    written: list[Path] = []
    created_dirs: list[Path] = []
    failure: str | None = None
    for _rel, source, target in planned:
        temp = target.with_name(target.name + ".flash-apply.tmp")
        try:
            # Remember every directory this apply creates so rollback can remove it.
            missing_dirs: list[Path] = []
            probe = target.parent
            while not probe.exists() and probe != probe.parent:
                missing_dirs.append(probe)
                probe = probe.parent
            target.parent.mkdir(parents=True, exist_ok=True)
            created_dirs.extend(d for d in missing_dirs if d.exists())
            shutil.copy2(source, temp)
            atomic_io._replace_with_retry(temp, target)
            written.append(target)
        except Exception as exc:  # noqa: BLE001 - ANY failure must reach the rollback below
            failure = f"{target}: {type(exc).__name__}: {exc}"
            try:
                temp.unlink()
            except OSError:
                pass
            # The replace may have landed before the error surfaced; treat the
            # failing target as touched so rollback restores it too.
            written.append(target)
            break

    if failure is None:
        return {
            "applied": sorted(str(t) for t in written),
            "refused": False,
            "reasons": [],
            "integrity": "verified",
        }

    unrestored: list[tuple[str, str]] = []
    restored: list[str] = []
    for target in reversed(written):
        try:
            original = originals.get(target)
            if original is None:
                if target.exists():
                    _remove_created(target)
            else:
                try:
                    unchanged = target.read_bytes() == original
                except OSError:
                    unchanged = False
                if not unchanged:
                    _restore_bytes(target, original)
            restored.append(str(target))
        except OSError as exc:
            unrestored.append((str(target), f"{target}: {exc}"))
    # Directories this apply created go too (deepest first); report any that stay.
    leftover_dirs: list[str] = []
    for directory in sorted(set(created_dirs), key=lambda d: len(d.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            if directory.exists():
                leftover_dirs.append(str(directory))
    if not unrestored:
        report = {
            "applied": [],
            "refused": True,
            "reasons": [failure],
            "integrity": "verified",
            "rolled_back": True,
            "rolled_back_files": sorted(restored),
        }
        if leftover_dirs:
            report["rollback_leftover_dirs"] = sorted(leftover_dirs)
        return report
    affected = sorted(name for name, _ in unrestored)
    return {
        "applied": affected,
        "refused": True,
        "reasons": [failure] + [text for _, text in unrestored],
        "integrity": "indeterminate",
        "rolled_back": False,
        "rollback_incomplete": True,
        "affected_files": affected,
        "rolled_back_files": sorted(restored),
        "rollback_leftover_dirs": sorted(leftover_dirs),
    }


def remap_to_staged(text: str, staged: StagedPackage) -> str:
    """Rewrite the EXACT declared real paths in ``text`` to their staged spelling.

    Only the manifest's own targets (write, create, read_context) are rewritten:
    any other workspace path in the body may be literal file CONTENT
    (``DATA_DIR=<ws>\\data``) and is left alone. A match must start and end at a
    path boundary, so a sibling such as ``<ws>\\data.txt2`` or ``<ws>2\\x`` is
    never half-rewritten. Case-insensitive, both slash styles, longest first.
    """
    import re

    mapping: dict[str, Path] = {}

    def add(real: Path, staged_path: Path) -> None:
        variants = {str(real), real.as_posix()}
        try:
            resolved = real.resolve()
            variants.update({str(resolved), resolved.as_posix()})
        except (OSError, RuntimeError):
            pass
        for variant in variants:
            if variant:
                mapping.setdefault(variant.lower(), staged_path)

    for real_text, staged_text in staged.path_map().items():
        add(Path(real_text), Path(staged_text))
    if not mapping:
        return text
    ordered = sorted(mapping, key=len, reverse=True)
    pattern = re.compile(
        r"(?<![\w\-])(?:" + "|".join(re.escape(v) for v in ordered) + r")(?![\w\-]|\.\w)",
        re.IGNORECASE,
    )

    def repl(match: "re.Match[str]") -> str:
        target = mapping[match.group(0).lower()]
        return target.as_posix() if "/" in match.group(0) else str(target)

    return pattern.sub(repl, text)


def prompt_appendix(staged: StagedPackage, real_table: bool = False) -> str:
    """Tell the worker where its files actually are.

    Without this the worker works from the real paths in the brain's prompt,
    edits the live tree directly, and the staged copy it was given is never
    touched -- which reads back as "the worker changed nothing".
    """
    repo_enabled = bool(staged.repo_staging and staged.repo_staging.get("enabled"))
    if not staged.baseline and not staged.create_targets and not repo_enabled:
        return ""
    lines = [
        "",
        "WORKING COPY -- USE THESE PATHS AND NO OTHERS.",
        "Every file you may read or change has been copied to a disposable tree.",
        "Do not open, read or write the original locations; use the staged path.",
        "",
    ]
    for rel in sorted(staged.write_targets):
        lines.append(f"  EDIT   {staged.staged_path(rel)}")
    for rel in sorted(staged.create_targets):
        lines.append(f"  CREATE {staged.staged_path(rel)}")
    for rel in sorted(staged.read_only):
        lines.append(f"  READ   {staged.staged_path(rel)}")
    if real_table:
        lines.append("")
        lines.append(
            "PATH TABLE (workspace-relative path -> staged path). Edit and create files ONLY at the "
            "staged paths; the left column is the file's path relative to the real workspace, for "
            "reference in file content when needed."
        )
        for real, staged_path in sorted(staged.path_map().items()):
            try:
                shown = Path(real).relative_to(staged.workspace_root).as_posix()
            except ValueError:
                shown = Path(real).name
            lines.append(f"  {shown} -> {staged_path}")
    if repo_enabled:
        lines.append("")
        lines.append(
            "The whole project is staged read-only so you can import modules and run tests; "
            "you may change only the allowed files; any other change rejects the package."
        )
    lines.append("")
    lines.append("Do not delete or rename anything. Do not create undeclared files.")
    return "\n".join(lines)


def containment_receipt(
    staged: StagedPackage | None,
    manifest: dict[str, Any] | None,
    changes: dict[str, Any] | None,
    apply_report: dict[str, Any] | None,
) -> dict[str, Any]:
    """The honest description of what was and was not verified.

    ``other_paths`` is always ``not_watched``. Nothing here observes the wider
    tree, and reporting silence as "unchanged" would be a claim this module
    cannot support.
    """
    declared = "not_applicable"
    if apply_report is not None:
        declared = apply_report.get("integrity", "indeterminate")
    elif changes is not None:
        violated = bool(changes.get("undeclared")) or (
            bool(staged and staged.repo_staging is not None and changes.get("deleted"))
        )
        declared = "indeterminate" if violated else "verified"
    receipt: dict[str, Any] = {
        "containment_mode": staged.containment_mode if staged else "none",
        "os_write_barrier": False,
        "isolation_note": (
            "The worker runs as the owner's Windows user with tool access enabled. "
            "Staging bounds accidents, not a determined process."
        ),
        "manifest": {
            "files": (manifest or {}).get("files", 0),
            "bytes": (manifest or {}).get("bytes", 0),
            "writes": [str(p) for p in (manifest or {}).get("writes", [])],
            "creates": [str(p) for p in (manifest or {}).get("creates", [])],
            "read_context": [str(p) for p in (manifest or {}).get("read_context", [])],
        },
        "integrity": {
            "declared_paths": declared,
            "other_paths": "not_watched",
        },
        "staging_diff": changes or {},
    }
    if staged is not None and staged.repo_staging is not None:
        receipt["repo_staging"] = dict(staged.repo_staging)
    return receipt
