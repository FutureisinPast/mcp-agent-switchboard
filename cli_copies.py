"""Discover, version-rank, and cache Codex and Claude CLI copies and model lists."""

from __future__ import annotations

import copy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterable, Mapping

from atomic_io import FileLock, atomic_write_text
import broker_layout

WINDOWS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_REAL_POPEN = subprocess.Popen if isinstance(subprocess.Popen, type) else ()

CLAUDE_ALIASES = ("opus", "sonnet", "haiku", "fable")

_EXTENSION_HOSTS = (
    ".antigravity-ide",
    ".antigravity",
    ".vscode",
    ".vscode-insiders",
    ".cursor",
    ".windsurf",
)

CODEX_MODEL_KEYS = (
    "slug",
    "id",
    "display_name",
    "description",
    "visibility",
    "priority",
    "default_reasoning_level",
    "supported_reasoning_levels",
    "capabilities",
    "upgrade",
)

_VERSION_RE = re.compile(
    r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?",
    re.ASCII,
)
_PLATFORM_SUFFIX_RE = re.compile(
    r"-(?:win32|linux|darwin|alpine|universal)(?:-(?:x64|arm64|ia32|armhf))?$",
    re.IGNORECASE,
)
_CLAUDE_ID_RE = re.compile(
    rb"claude-(?:opus|sonnet|haiku|fable)-\d{1,2}(?:-\d{1,2})?(?!(?:\d|-\d))",
    re.ASCII,
)

_VERSION_CACHE_TTL_SECONDS = 600.0
_FAILURE_CACHE_TTL_SECONDS = 60.0
_SCAN_CHUNK_BYTES = 64 * 1024
_SCAN_OVERLAP_BYTES = 64
_SCAN_GUARD_BYTES = 32
_LAUNCHER_MAX_BYTES = 16 * 1024

_VERSION_CACHE_LOCK = threading.Lock()
_VERSION_CACHE: dict[tuple[str, int, int], tuple[str | None, float | None]] = {}


def _norm_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _safe_exists(path: str | Path) -> bool:
    try:
        return os.path.exists(str(path))
    except OSError:
        return False


def _safe_stat(path: str | Path) -> tuple[int | None, int | None]:
    try:
        st = os.stat(str(path))
        return st.st_mtime_ns, st.st_size
    except OSError:
        return None, None


def extension_roots() -> list[Path]:
    """Return existing IDE extension root directories."""
    raw = os.environ.get("AGENT_BROKER_IDE_EXTENSION_ROOTS")
    if raw is not None:
        if not raw:
            return []
        candidates = [Path(part).expanduser() for part in raw.split(os.pathsep) if part.strip()]
    else:
        home = Path.home()
        candidates = [home / name / "extensions" for name in _EXTENSION_HOSTS]
    return [path for path in candidates if _safe_is_dir(path)]


def version_key(text: Any) -> tuple | None:
    """Return a comparable tuple for the first x.y.z version in text, or None."""
    if not isinstance(text, str) or not text:
        return None
    match = _VERSION_RE.search(text)
    if not match:
        return None
    core = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
    pre_raw = match.group(4)
    if pre_raw is None:
        return (core, 1, ())
    # Tag parts so numeric and non-numeric identifiers never compare directly.
    pre = tuple(
        (0, int(part)) if part.isascii() and part.isdigit() else (1, part)
        for part in pre_raw.split(".")
    )
    return (core, 0, pre)


def _folder_version_key(folder_name: str, prefix: str) -> tuple:
    tail = folder_name[len(prefix) :]
    stripped = _PLATFORM_SUFFIX_RE.sub("", tail)
    vk = version_key(stripped) or version_key(folder_name)
    return (1, vk) if vk is not None else (0, ())


def _find_codex_binary(folder: Path) -> Path | None:
    bin_dir = folder / "bin"
    if not _safe_is_dir(bin_dir):
        return None
    try:
        subdirs = sorted((p for p in bin_dir.iterdir() if _safe_is_dir(p)), key=lambda p: p.name)
    except OSError:
        return None
    names = ("codex.exe", "codex") if os.name == "nt" else ("codex", "codex.exe")
    for name in names:
        for sub in subdirs:
            candidate = sub / name
            if _safe_is_file(candidate):
                return candidate
    return None


def _find_claude_binary(folder: Path) -> Path | None:
    native_dir = folder / "resources" / "native-binary"
    if not _safe_is_dir(native_dir):
        return None
    names = ("claude.exe", "claude") if os.name == "nt" else ("claude", "claude.exe")
    for name in names:
        candidate = native_dir / name
        if _safe_is_file(candidate):
            return candidate
    return None


def _extension_copies(
    roots: Iterable[str | Path] | None,
    prefix: str,
    finder: Callable[[Path], Path | None],
) -> list[str]:
    root_paths = extension_roots() if roots is None else [Path(r) for r in roots]
    found: list[str] = []
    seen: set[str] = set()
    for root in root_paths:
        try:
            children = [
                p
                for p in root.iterdir()
                if p.name.lower().startswith(prefix) and _safe_is_dir(p)
            ]
        except OSError:
            continue
        children.sort(key=lambda p: (_folder_version_key(p.name, prefix), p.name), reverse=True)
        for folder in children:
            binary = finder(folder)
            if binary is None:
                continue
            key = _norm_key(binary)
            if key not in seen:
                seen.add(key)
                found.append(str(binary))
            break
    return found


def codex_extension_copies(roots: Iterable[str | Path] | None = None) -> list[str]:
    """Return the newest valid Codex binary path per extension root."""
    return _extension_copies(roots, "openai.chatgpt-", _find_codex_binary)


def claude_extension_copies(roots: Iterable[str | Path] | None = None) -> list[str]:
    """Return the newest valid Claude binary path per extension root."""
    return _extension_copies(roots, "anthropic.claude-code-", _find_claude_binary)


_PACKAGES_KEY = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"


def _registry_package_roots() -> list[tuple[str, str]]:
    """Return (package name, root folder) of installed Codex desktop packages."""
    import winreg

    found: list[tuple[str, str]] = []
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PACKAGES_KEY) as packages:
        index = 0
        while True:
            try:
                name = winreg.EnumKey(packages, index)
            except OSError:
                break
            index += 1
            if not name.startswith("OpenAI.Codex_"):
                continue
            try:
                with winreg.OpenKey(packages, name) as sub:
                    root, _ = winreg.QueryValueEx(sub, "PackageRootFolder")
            except OSError:
                continue
            if isinstance(root, str) and root:
                found.append((name, root))
    return found


def codex_desktop_copies() -> list[str]:
    """Return the Codex program inside the installed desktop app, newest package first."""
    raw = os.environ.get("AGENT_BROKER_CODEX_DESKTOP_ROOT")
    try:
        if raw is not None:
            roots = [("", part) for part in raw.split(os.pathsep) if part.strip()]
        elif os.name == "nt":
            roots = sorted(
                _registry_package_roots(),
                key=lambda item: (version_key(item[0]) or ((0, 0, 0), 0, ()), item[0]),
                reverse=True,
            )
        else:
            return []
        found: list[str] = []
        for _, root in roots:
            for name in ("codex.exe", "codex"):
                candidate = Path(root) / "app" / "resources" / name
                if _safe_is_file(candidate):
                    if str(candidate) not in found:
                        found.append(str(candidate))
                    break
        return found
    except Exception:
        return []


def codex_host_copies(*, now: float | None = None, max_age_days: float = 30) -> list[str]:
    """Return the Codex programs in use: fresh IDE copies, then the desktop app."""
    now_ts = float(time.time() if now is None else now)
    limit = now_ts - max_age_days * 86400
    found: list[str] = []
    seen: set[str] = set()
    ide = []
    for path in codex_extension_copies():
        mtime_ns, _ = _safe_stat(path)
        if mtime_ns is not None and mtime_ns / 1e9 >= limit:
            ide.append(path)
    for path in [*ide, *codex_desktop_copies()]:
        key = _norm_key(path)
        if key not in seen:
            seen.add(key)
            found.append(path)
    return found


def _model_visible(model: Mapping[str, Any]) -> bool:
    return model.get("visibility", "list") in ("list", None)


def _model_names(model: Mapping[str, Any]) -> set[str]:
    return {
        str(model[key]).strip().lower()
        for key in ("slug", "id")
        if model.get(key) is not None and str(model[key]).strip()
    }


def common_models(copies: Iterable[CodexCopy]) -> list[dict[str, Any]]:
    """Return the best copy's visible models that every non-empty copy lists too."""
    used = [c for c in copies if c.models]
    best = best_codex_copy(used)
    if best is None:
        return []
    others = [
        set().union(*(_model_names(m) for m in c.models if isinstance(m, Mapping) and _model_visible(m)))
        for c in used
    ]
    result: list[dict[str, Any]] = []
    for model in best.models:
        if not isinstance(model, Mapping) or not _model_visible(model):
            continue
        names = _model_names(model)
        if names and all(names & listed for listed in others):
            result.append(copy.deepcopy(dict(model)))
    return result


def cli_version(path: str | Path, timeout: float = 10) -> str | None:
    """Run [path, '--version'] and return version text, cached by file signature."""
    if not path:
        return None
    path_str = str(path)
    mtime_ns, size = _safe_stat(path_str)
    cache_key = (_norm_key(path_str), mtime_ns, size) if mtime_ns is not None and size is not None else None
    if cache_key is not None:
        now = time.monotonic()
        with _VERSION_CACHE_LOCK:
            cached = _VERSION_CACHE.get(cache_key)
            if cached is not None:
                value, expires_at = cached
                if expires_at is None or now < expires_at:
                    return value

    result: str | None = None
    try:
        proc = subprocess.run(
            [path_str, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=WINDOWS_NO_WINDOW,
        )
        if proc.returncode == 0:
            raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
            for line in raw.splitlines():
                stripped = line.strip()
                if stripped:
                    result = stripped
                    break
    except Exception:
        result = None

    if cache_key is not None:
        # A launcher file (npm shim) keeps its signature when the program behind it updates.
        ttl = _VERSION_CACHE_TTL_SECONDS if result is not None else _FAILURE_CACHE_TTL_SECONDS
        expires_at = time.monotonic() + ttl
        with _VERSION_CACHE_LOCK:
            _VERSION_CACHE[cache_key] = (result, expires_at)
    return result


def newest_copy(
    paths: Iterable[str | Path],
    version_of: Callable[[str], str | None] | None = None,
) -> str | None:
    """Pick the highest-version path, preserving order on ties and preferring known versions."""
    version_of = version_of or cli_version
    items = [str(p) for p in paths if p]
    if not items:
        return None

    def _rank(entry: tuple[int, str]) -> tuple:
        idx, item = entry
        try:
            ver_text = version_of(item)
        except Exception:
            ver_text = None
        vk = version_key(ver_text)
        return (1, vk, -idx) if vk is not None else (0, (), -idx)

    _, best_path = max(enumerate(items), key=_rank)
    return best_path


def probe_many(items: Iterable[Any], func: Callable[[Any], Any], deadline_seconds: float) -> dict[Any, Any]:
    """Run func(item) in daemon threads and return results finished before deadline_seconds."""
    item_list = list(items)
    if not item_list:
        return {}
    results: dict[Any, Any] = {}
    remaining = len(item_list)
    cond = threading.Condition()

    def _worker(item: Any) -> None:
        try:
            value = func(item)
            ok = True
        except Exception:
            value = None
            ok = False
        with cond:
            nonlocal remaining
            if ok:
                results[item] = value
            remaining -= 1
            if remaining == 0:
                cond.notify_all()

    for item in item_list:
        thread = threading.Thread(target=_worker, args=(item,), daemon=True)
        thread.start()

    end = time.monotonic() + max(0.0, float(deadline_seconds))
    with cond:
        while remaining > 0:
            left = end - time.monotonic()
            if left <= 0:
                break
            cond.wait(timeout=left)
        return dict(results)


@dataclass
class CodexCopy:
    path: str
    version: str | None
    models: list[dict[str, Any]]
    fresh: bool


def _filter_codex_models(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    filtered: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        trimmed = {key: copy.deepcopy(item[key]) for key in CODEX_MODEL_KEYS if key in item}
        if trimmed:
            filtered.append(trimmed)
    return filtered


def _load_cache_copies(cache_path: Path) -> dict[str, dict[str, Any]]:
    try:
        if not cache_path.is_file():
            return {}
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(data, dict) or data.get("schema") != 1:
        return {}
    copies = data.get("copies")
    if not isinstance(copies, dict):
        return {}
    return {
        str(k): dict(v)
        for k, v in copies.items()
        if isinstance(k, str) and isinstance(v, dict)
    }


def _save_cache_copies(
    cache_path: Path,
    updates: dict[str, dict[str, Any]],
    active_keys: set[str],
) -> None:
    lock_path = cache_path.with_suffix(".lock")
    try:
        with FileLock(lock_path, timeout=5.0):
            merged = _load_cache_copies(cache_path)
            merged.update(updates)
            pruned = {
                key: entry
                for key, entry in merged.items()
                if key in active_keys or _safe_exists(key)
            }
            payload = json.dumps({"schema": 1, "copies": pruned}, separators=(",", ":"))
            atomic_write_text(cache_path, payload, encoding="utf-8")
    except OSError:
        pass


def _is_entry_fresh(
    entry: dict[str, Any] | None,
    mtime_ns: int | None,
    size: int | None,
    now_ts: float,
    ttl_seconds: float,
    refresh: bool,
) -> bool:
    if refresh or not entry:
        return False
    if entry.get("mtime_ns") != mtime_ns or entry.get("size") != size:
        return False
    try:
        age = now_ts - float(entry["observed_at"])
    except (KeyError, TypeError, ValueError):
        return False
    return 0.0 <= age < ttl_seconds


def _safe_version_of(version_of: Callable[[str], str | None], path_str: str) -> str | None:
    try:
        ver = version_of(path_str)
    except Exception:
        return None
    return ver if isinstance(ver, str) and ver else None


def codex_copies(
    home: str | Path | None,
    paths: Iterable[str | Path],
    fetch: Callable[[str], list[dict[str, Any]] | None],
    *,
    version_of: Callable[[str], str | None] | None = None,
    ttl_seconds: float = 600,
    deadline_seconds: float = 30,
    now: float | None = None,
    refresh: bool = False,
) -> list[CodexCopy]:
    """Return cached or freshly probed Codex model lists in the order of paths."""
    version_of = version_of or cli_version
    home_dir = Path(home) if home is not None else broker_layout.broker_home()
    cache_path = home_dir / "codex-models.json"
    now_ts = float(time.time() if now is None else now)

    path_items = [str(p) for p in paths]
    cached_all = _load_cache_copies(cache_path)
    stats_by_key: dict[str, tuple[int | None, int | None]] = {}
    first_path_by_key: dict[str, str] = {}
    stale_keys: list[str] = []

    for path_str in path_items:
        key = _norm_key(path_str)
        if key in first_path_by_key:
            continue
        first_path_by_key[key] = path_str
        mtime_ns, size = _safe_stat(path_str)
        stats_by_key[key] = (mtime_ns, size)
        entry = cached_all.get(key)
        has_models = bool(entry and _filter_codex_models(entry.get("models")))
        if not (has_models and _is_entry_fresh(entry, mtime_ns, size, now_ts, ttl_seconds, refresh)):
            stale_keys.append(key)

    probed: dict[str, tuple[str | None, list[dict[str, Any]]]] = {}
    if stale_keys:
        def _fetch_one(key: str) -> tuple[str | None, list[dict[str, Any]]]:
            target = first_path_by_key[key]
            models = _filter_codex_models(fetch(target))
            ver = _safe_version_of(version_of, target)
            return ver, models

        probed = probe_many(stale_keys, _fetch_one, deadline_seconds)

    updates: dict[str, dict[str, Any]] = {}
    resolved: dict[str, CodexCopy] = {}
    for key, path_str in first_path_by_key.items():
        prev = cached_all.get(key)
        prev_models = _filter_codex_models(prev.get("models")) if prev else []
        prev_ver = prev.get("version") if prev and isinstance(prev.get("version"), str) else None

        if key not in stale_keys:
            resolved[key] = CodexCopy(
                path=path_str,
                version=prev_ver,
                models=prev_models,
                fresh=True,
            )
            continue

        probed_ver, new_models = probed.get(key, (None, []))
        ver = probed_ver if probed_ver is not None else prev_ver
        if new_models:
            mtime_ns, size = stats_by_key[key]
            updates[key] = {
                "mtime_ns": mtime_ns,
                "size": size,
                "version": ver,
                "observed_at": now_ts,
                "models": new_models,
            }
            resolved[key] = CodexCopy(path=path_str, version=ver, models=new_models, fresh=True)
        elif prev_models:
            resolved[key] = CodexCopy(path=path_str, version=ver, models=prev_models, fresh=False)
        else:
            resolved[key] = CodexCopy(path=path_str, version=ver, models=[], fresh=False)

    has_dead_entries = any(
        key not in first_path_by_key and not _safe_exists(key)
        for key in cached_all
    )
    if updates or has_dead_entries:
        _save_cache_copies(cache_path, updates, set(first_path_by_key))

    results: list[CodexCopy] = []
    for path_str in path_items:
        base = resolved[_norm_key(path_str)]
        results.append(
            CodexCopy(
                path=path_str,
                version=base.version,
                models=copy.deepcopy(base.models),
                fresh=base.fresh,
            )
        )
    return results


def stored_codex_copies(home: str | Path | None, paths: Iterable[str | Path]) -> list[CodexCopy]:
    """Return stored non-empty lists whose file signature still matches; starts no program."""
    home_dir = Path(home) if home is not None else broker_layout.broker_home()
    cached = _load_cache_copies(home_dir / "codex-models.json")
    stored: list[CodexCopy] = []
    for path in paths:
        path_str = str(path)
        entry = cached.get(_norm_key(path_str))
        if not entry:
            continue
        if (entry.get("mtime_ns"), entry.get("size")) != _safe_stat(path_str):
            continue
        models = _filter_codex_models(entry.get("models"))
        if models:
            ver = entry.get("version") if isinstance(entry.get("version"), str) else None
            stored.append(CodexCopy(path=path_str, version=ver, models=models, fresh=False))
    return stored


def best_codex_copy(copies: Iterable[CodexCopy]) -> CodexCopy | None:
    """Return the highest-version CodexCopy with a non-empty model list."""
    non_empty = [c for c in copies if c.models]
    if not non_empty:
        return None

    def _rank(entry: tuple[int, CodexCopy]) -> tuple:
        idx, item = entry
        vk = version_key(item.version)
        return (1, vk, -idx) if vk is not None else (0, (), -idx)

    _, best = max(enumerate(non_empty), key=_rank)
    return best


def copy_for_model(copies: Iterable[CodexCopy], model_id: str) -> str | None:
    """Return the first copy path whose models contain model_id by slug or id."""
    if not model_id:
        return None
    target = str(model_id).strip().lower()
    if not target:
        return None
    for item in copies:
        for model in item.models or ():
            if not isinstance(model, Mapping):
                continue
            for field in ("slug", "id"):
                value = model.get(field)
                if value is not None and str(value).strip().lower() == target:
                    return item.path
    return None


def _kill_process(proc: Any, exe: str) -> None:
    try:
        alive = proc.poll() is None
    except Exception:
        alive = True
    if not alive:
        return
    # Terminate the whole process tree for Windows batch launchers so wrapped children exit too.
    if os.name == "nt" and isinstance(proc, _REAL_POPEN) and exe.lower().endswith((".cmd", ".bat")):
        pid = getattr(proc, "pid", None)
        if pid:
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                    creationflags=WINDOWS_NO_WINDOW,
                )
            except Exception:
                pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def read_claude_alias(
    exe: str | Path,
    alias: str,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 20,
) -> str | None:
    """Probe a Claude CLI alias from its stream-json init line and kill the child at once."""
    if not exe or not alias:
        return None
    exe_str = str(exe)
    source_env = os.environ if env is None else env
    child_env = {
        str(k): str(v)
        for k, v in source_env.items()
        if not str(k).upper().startswith(("CLAUDECODE", "CLAUDE_CODE"))
    }
    child_env["AGENT_BROKER_CHILD"] = "1"
    cmd = [
        exe_str,
        "-p",
        "ok",
        "--model",
        str(alias),
        "--output-format",
        "stream-json",
        "--verbose",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--setting-sources",
        "",
        "--tools",
        "",
    ]

    # One fixed folder: Claude keeps a project entry per working folder.
    tmp_dir = os.path.join(tempfile.gettempdir(), "agent-broker-claude-probe")
    try:
        os.makedirs(tmp_dir, exist_ok=True)
    except OSError:
        return None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=tmp_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=child_env,
            creationflags=WINDOWS_NO_WINDOW,
        )
    except Exception:
        return None

    line_q: queue.Queue[str | None] = queue.Queue()

    def _reader() -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    line_q.put(line)
        except Exception:
            pass
        finally:
            line_q.put(None)

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    try:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                line = line_q.get(timeout=left)
            except queue.Empty:
                return None
            if line is None:
                return None
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except Exception:
                continue
            if (
                isinstance(obj, dict)
                and obj.get("type") == "system"
                and obj.get("subtype") == "init"
            ):
                model = obj.get("model")
                if not isinstance(model, str):
                    return None
                model = model.strip()
                if model.endswith("[1m]"):
                    model = model[:-4].rstrip()
                return model or None
    finally:
        _kill_process(proc, exe_str)
        reader.join(timeout=0.3)
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except Exception:
            pass


def _is_small_text_launcher(path: Path) -> bool:
    if path.suffix != "":
        return False
    _, size = _safe_stat(path)
    if size is None or size > _LAUNCHER_MAX_BYTES:
        return False
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if b"\x00" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _resolve_claude_scan_target(exe_path: Path) -> Path | None:
    suffix = exe_path.suffix.lower()
    if suffix in {".cmd", ".ps1"} or _is_small_text_launcher(exe_path):
        bin_dir = exe_path.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin"
        names = ("claude.exe", "claude") if os.name == "nt" else ("claude", "claude.exe")
        for name in names:
            candidate = bin_dir / name
            if _safe_is_file(candidate):
                return candidate
        return None
    return exe_path


def scan_claude_ids(exe: str | Path) -> list[str]:
    """Scan a Claude binary in overlapping chunks for distinct model IDs."""
    if not exe:
        return []
    exe_path = Path(exe)
    if not _safe_is_file(exe_path):
        return []
    target = _resolve_claude_scan_target(exe_path)
    if target is None or not _safe_is_file(target):
        return []

    found: list[str] = []
    seen: set[str] = set()
    tail = b""
    try:
        with target.open("rb") as handle:
            chunk = handle.read(_SCAN_CHUNK_BYTES)
            while chunk:
                next_chunk = handle.read(_SCAN_CHUNK_BYTES)
                buf = tail + chunk
                is_eof = not next_chunk
                # Hold back boundary bytes until next chunk arrives so lookahead sees real trailing bytes.
                safe_end = len(buf) if is_eof else max(0, len(buf) - _SCAN_GUARD_BYTES)
                for match in _CLAUDE_ID_RE.finditer(buf):
                    if match.end() > safe_end:
                        continue
                    id_str = match.group(0).decode("ascii")
                    if id_str not in seen:
                        seen.add(id_str)
                        found.append(id_str)
                tail = buf[-_SCAN_OVERLAP_BYTES:] if not is_eof else b""
                chunk = next_chunk
    except OSError:
        return []
    return found


def _clean_aliases(raw: Any) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(k): str(v).strip()
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }


def _clean_ids(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str) and item and item not in seen:
            seen.add(item)
            cleaned.append(item)
    return cleaned


def claude_models(
    home: str | Path | None,
    exe: str | Path,
    *,
    read_alias: Callable[[str, str], str | None] | None = None,
    scan: Callable[[str], list[str]] | None = None,
    version_of: Callable[[str], str | None] | None = None,
    ttl_seconds: float = 21600,
    deadline_seconds: float = 30,
    now: float | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Return cached or freshly probed Claude aliases and scanned IDs for exe."""
    read_alias = read_alias or read_claude_alias
    scan = scan or scan_claude_ids
    version_of = version_of or cli_version
    exe_str = "" if exe is None else str(exe)
    if not exe_str:
        return {"path": "", "version": None, "aliases": {}, "ids": [], "fresh": False}

    home_dir = Path(home) if home is not None else broker_layout.broker_home()
    cache_path = home_dir / "claude-models.json"
    now_ts = float(time.time() if now is None else now)
    key = _norm_key(exe_str)
    mtime_ns, size = _safe_stat(exe_str)

    cached_all = _load_cache_copies(cache_path)
    prev = cached_all.get(key)
    prev_aliases = _clean_aliases(prev.get("aliases")) if prev else {}
    prev_ids = _clean_ids(prev.get("ids")) if prev else []
    prev_ver = prev.get("version") if prev and isinstance(prev.get("version"), str) else None

    has_dead_entries = any(k != key and not _safe_exists(k) for k in cached_all)

    if prev_aliases and _is_entry_fresh(prev, mtime_ns, size, now_ts, ttl_seconds, refresh):
        if has_dead_entries:
            _save_cache_copies(cache_path, {}, {key})
        return {
            "path": exe_str,
            "version": prev_ver,
            "aliases": dict(prev_aliases),
            "ids": list(prev_ids),
            "fresh": True,
        }

    ver = _safe_version_of(version_of, exe_str)
    if ver is None and prev and prev.get("mtime_ns") == mtime_ns and prev.get("size") == size:
        ver = prev_ver

    try:
        scanned_ids = _clean_ids(scan(exe_str))
    except Exception:
        scanned_ids = []
    merged_ids = scanned_ids if scanned_ids else prev_ids

    alias_results = probe_many(
        CLAUDE_ALIASES,
        lambda alias: read_alias(exe_str, alias),
        deadline_seconds,
    )

    merged_aliases = dict(prev_aliases)
    succeeded = 0
    for alias in CLAUDE_ALIASES:
        val = alias_results.get(alias)
        if isinstance(val, str) and val.strip():
            merged_aliases[alias] = val.strip()
            succeeded += 1

    fresh = succeeded > 0
    updates: dict[str, dict[str, Any]] = {}
    if fresh:
        updates[key] = {
            "mtime_ns": mtime_ns,
            "size": size,
            "version": ver,
            "observed_at": now_ts,
            "aliases": merged_aliases,
            "ids": merged_ids,
        }
    elif merged_ids and not prev:
        # Preserve scanned IDs without marking failed aliases as fresh.
        updates[key] = {
            "mtime_ns": mtime_ns,
            "size": size,
            "version": ver,
            "observed_at": None,
            "aliases": merged_aliases,
            "ids": merged_ids,
        }
    elif prev and scanned_ids and scanned_ids != prev_ids:
        updated_prev = dict(prev)
        updated_prev["ids"] = merged_ids
        updates[key] = updated_prev

    if updates or has_dead_entries:
        _save_cache_copies(cache_path, updates, {key})

    return {
        "path": exe_str,
        "version": ver,
        "aliases": merged_aliases,
        "ids": list(merged_ids),
        "fresh": fresh,
    }


def stored_claude_models(home: str | Path | None, exe: str | Path) -> dict[str, Any] | None:
    """Return stored aliases, ids and version for exe if its file signature matches; starts no program."""
    exe_str = "" if exe is None else str(exe)
    if not exe_str:
        return None
    home_dir = Path(home) if home is not None else broker_layout.broker_home()
    entry = _load_cache_copies(home_dir / "claude-models.json").get(_norm_key(exe_str))
    if not entry or (entry.get("mtime_ns"), entry.get("size")) != _safe_stat(exe_str):
        return None
    ver = entry.get("version")
    return {
        "aliases": _clean_aliases(entry.get("aliases")),
        "ids": _clean_ids(entry.get("ids")),
        "version": ver if isinstance(ver, str) else None,
    }


def previous_claude_models(home: str | Path | None, exe: str | Path) -> dict[str, Any] | None:
    """Return the most recent OTHER copy's stored aliases, ids and version; starts no program."""
    exe_str = "" if exe is None else str(exe)
    key = _norm_key(exe_str) if exe_str else None
    home_dir = Path(home) if home is not None else broker_layout.broker_home()
    copies = _load_cache_copies(home_dir / "claude-models.json")
    best_rank: tuple | None = None
    best_result: dict[str, Any] | None = None
    for copy_key, entry in copies.items():
        if key is not None and copy_key == key:
            continue
        aliases = _clean_aliases(entry.get("aliases"))
        ids = _clean_ids(entry.get("ids"))
        if not aliases and not ids:
            continue
        obs = entry.get("observed_at")
        has_obs = isinstance(obs, (int, float)) and not isinstance(obs, bool)
        obs_val = float(obs) if has_obs else 0.0
        ver = entry.get("version")
        vk = version_key(ver) if isinstance(ver, str) else None
        mtime = entry.get("mtime_ns")
        mtime_val = int(mtime) if isinstance(mtime, int) and not isinstance(mtime, bool) else 0
        rank = (1 if has_obs else 0, obs_val, 1 if vk is not None else 0, vk or (), mtime_val)
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_result = {
                "aliases": aliases,
                "ids": ids,
                "version": ver if isinstance(ver, str) else None,
            }
    return best_result
