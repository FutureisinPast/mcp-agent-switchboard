from __future__ import annotations

import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys

import pytest

import agent_broker_entry
import hierarchy_install
import setup_sync as sync


PASSPHRASE = "synthetic test passphrase"
OLD = PureWindowsPath("X:/Example Group/sample.repo")
OLD_BUCKET = "X--Example-Group-sample-repo"
STAMP = 1_700_000_000_000_000_000


@pytest.fixture(autouse=True)
def cryptography():
    pytest.importorskip("cryptography")


def locations(base: Path) -> sync.Locations:
    broker = base / "broker-home"
    return sync.Locations(base / "home", broker, broker / sync.REGISTRY, base / "broker-checkout")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    source = locations(tmp_path / "source")
    target = locations(tmp_path / "target")
    for key in sync.SETTINGS_PATTERNS:
        monkeypatch.delenv(key, raising=False)
    for key, value in {
        "HOME": tmp_path / "process-home",
        "USERPROFILE": tmp_path / "process-home",
        "GIT_CONFIG_GLOBAL": tmp_path / "git-global",
        "GIT_CONFIG_NOSYSTEM": "1",
        "AGENT_BROKER_HOME": source.broker,
    }.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.chdir(tmp_path)
    return source, target, tmp_path / "private.bundle", tmp_path / "moved to" / "sample_repo"


def put(path: Path, content: str | dict, *, mtime: int = STAMP) -> Path:
    native = sync._native(path)
    native.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, dict):
        content = json.dumps(content, indent=2) + "\n"
    native.write_bytes(content.encode("utf-8"))
    os.utime(native, ns=(mtime, mtime))
    return path


def registry(loc):
    put(loc.registry, {"sample": {"root": str(OLD), "out_dir": str(loc.registry.parent / "sample")}})


def source_memory(loc):
    return loc.claude_projects / OLD_BUCKET / "memory"


def envelope(file):
    return sync._decrypt(file.read_bytes(), PASSPHRASE)


def snapshot(base):
    native = sync._native(base)
    if os.name == "nt" and native == base:
        native = Path("\\\\?\\" + str(base))
    return {
        str(path.relative_to(native)): (
            (path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else None
        )
        for path in native.rglob("*")
    }


def test_round_trip_and_ciphertext_names(workspace, monkeypatch):
    source, target, bundle, new = workspace
    registry(source)
    old_memory = source_memory(source)
    put(old_memory / "another-topic.md", "Owner's notes\n")
    put(old_memory / "MEMORY.md", "- [Topic](another-topic.md)\n")
    put(source.broker / "projects/sample/map_config.json", {
        "git": {"repo": str(OLD), "branches": ["main"]},
        "switchboard": {
            "state_db": str(source.broker / "state.sqlite"),
            "match": {"root_prefixes": [str(OLD / "src")]},
        },
    })
    put(source.broker / "projects/sample/brief.json", {"full": "Start at X:\\External\\notes"})
    monkeypatch.setenv("AGENT_BROKER_FABLE_MODE", "on_request")
    monkeypatch.setenv("AGENT_BROKER_SAMPLE_API_KEY", "never-read-this-value")
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "setup", "export", "--out", str(bundle)])
    monkeypatch.setattr(sync.Locations, "current", lambda: source)
    answers = iter([PASSPHRASE, PASSPHRASE])
    prompts = []

    def getpass(prompt):
        prompts.append(prompt)
        return next(answers)

    monkeypatch.setattr(sync.getpass, "getpass", getpass)
    assert agent_broker_entry.run() == 0
    assert len(prompts) == 2
    encrypted = bundle.read_bytes()
    assert encrypted.startswith(sync.MAGIC)
    assert source.cache.read_bytes() == encrypted
    for fragment in (b"another-topic.md", b"Example Group", b"Owner's notes", b"manifest", b"setup-settings"):
        assert fragment not in encrypted
    manifest = envelope(bundle)
    assert manifest["roots"] == [str(OLD)]
    assert "AGENT_BROKER_SAMPLE_API_KEY" not in json.dumps(manifest)
    with pytest.raises(sync.SetupError, match="Missing --map"):
        sync.import_setup(target, bundle, PASSPHRASE, [])
    messages = sync.import_setup(target, bundle, PASSPHRASE, [f"{OLD}={new}"])
    assert sync._claude_bucket(OLD) == OLD_BUCKET
    assert sync._claude_bucket(PureWindowsPath("Y:/Other_Project/copy.file")) == "Y--Other-Project-copy-file"
    new_mem = target.claude_projects / sync._claude_bucket(new) / "memory"
    assert sync._native(new_mem / "another-topic.md").read_text() == "Owner's notes\n"
    assert not (target.claude_projects / OLD_BUCKET).exists()
    restored_registry = json.loads(target.registry.read_text())
    assert restored_registry["sample"] == {
        "root": str(new), "out_dir": str(target.registry.parent / "sample"),
    }
    restored_map = json.loads((target.broker / "projects/sample/map_config.json").read_text())
    assert restored_map["git"]["repo"] == str(new)
    assert restored_map["switchboard"]["state_db"] == str(target.broker / "state.sqlite")
    assert restored_map["switchboard"]["match"]["root_prefixes"] == [str(new / "src")]
    assert not (target.broker / "state.sqlite").exists()
    assert any("Unresolved absolute path" in line and "brief.json" in line for line in messages)
    monkeypatch.setenv("AGENT_BROKER_HOME", str(target.broker))
    monkeypatch.delenv("AGENT_BROKER_FABLE_MODE")
    sync.load_setting_defaults()
    assert os.environ["AGENT_BROKER_FABLE_MODE"] == "on_request"
    monkeypatch.setenv("AGENT_BROKER_FABLE_MODE", "off")
    sync.load_setting_defaults()
    assert os.environ["AGENT_BROKER_FABLE_MODE"] == "off"


def test_wrong_passphrase_tamper_and_header_validation(workspace):
    source, target, bundle, _ = workspace
    sync.export_setup(source, bundle, PASSPHRASE)
    good = bundle.read_bytes()
    with pytest.raises(sync.SetupError, match="Bundle authentication failed"):
        sync.import_setup(target, bundle, "wrong passphrase", [])
    for offset in (sync.HEADER.size - 1, len(good) - 1):
        corrupt = bytearray(good)
        corrupt[offset] ^= 1
        bundle.write_bytes(corrupt)
        with pytest.raises(sync.SetupError, match="Bundle authentication failed"):
            sync.import_setup(target, bundle, PASSPHRASE, [])
    corrupt = bytearray(good)
    corrupt[len(sync.MAGIC)] ^= 1
    bundle.write_bytes(corrupt)
    with pytest.raises(sync.SetupError, match="Unsupported setup bundle header"):
        sync.import_setup(target, bundle, PASSPHRASE, [])
    assert not target.home.parent.exists()


def test_allowlist_and_opt_in_history(workspace):
    source, _, bundle, _ = workspace
    registry(source)
    put(source_memory(source) / "topic.md", "Allowed")
    logs = source.broker / "projects/sample"
    note = {"type": "note", "id": "a", "text": "Current"}
    old_review = {"type": "status", "id": "a", "status": "pending", "reason": "old review"}
    new_review = {"type": "status", "id": "a", "status": "verified"}
    put(logs / "notes.jsonl", sync._dump_notes([note, old_review, new_review]))
    for path in (
        source_memory(source) / "credentials.md",
        source_memory(source) / "snapshot.json",
        source_memory(source).parent / "session.jsonl",
        source.home / ".codex" / "auth.json",
        source.broker / "state.sqlite",
        source.broker / "quarantine" / "item.md",
        logs / "events.jsonl",
        logs / "activity.jsonl",
        logs / "state.sqlite",
        source.registry.parent / "graph.json",
    ):
        put(path, "password = synthetic-value\n")
    for history in (False, True):
        sync.export_setup(source, bundle, PASSPHRASE, history=history)
        manifest = envelope(bundle)
        files = {entry["name"]: entry["text"] for entry in manifest["files"]}
        assert files.keys() == {
            sync.REGISTRY, "projects/sample/notes.jsonl", f"memory/{OLD_BUCKET}/topic.md",
        }
        assert ("old review" in files["projects/sample/notes.jsonl"]) is history


@pytest.mark.parametrize("secret", [
    "password = synthetic-value", "Authorization: Bearer synthetic.value",
    "UNRECOGNIZED_ENV=value", "-----BEGIN OPENSSH " "PRIVATE KEY-----",
    "sk-proj-" + "synthetic" * 4, "ghp_" + "synthetic" * 4,
])
def test_secret_scan_on_export(workspace, secret):
    source, _, bundle, _ = workspace
    put(source.home / ".claude/CLAUDE.md", f"# Rules\n{secret}\n")
    with pytest.raises(sync.SetupError, match=r"rules/CLAUDE.md, line 2") as error:
        sync.export_setup(source, bundle, PASSPHRASE)
    assert secret not in str(error.value)
    assert not bundle.exists()
    assert not source.cache.exists()


def test_secret_scan_on_import_and_dry_run(workspace):
    source, target, bundle, new = workspace
    registry(source)
    manifest = sync._export_manifest(source, False, [])
    manifest["files"].append({
        "name": "projects/sample/brief.json", "mtime": STAMP, "root": None,
        "text": '{\n"nested":{\n"passw\\u006frd":"synthetic-value"\n}\n}',
    })
    bundle.write_bytes(sync._encrypt(manifest, PASSPHRASE))
    for dry_run in (False, True):
        with pytest.raises(sync.SetupError, match=r"projects/sample/brief.json, line 3") as error:
            sync.import_setup(target, bundle, PASSPHRASE, [f"{OLD}={new}"], dry_run=dry_run)
        assert "synthetic-value" not in str(error.value)
        assert not target.home.parent.exists()


def test_export_refuses_checkout_broker_and_reparse(workspace):
    source, _, bundle, _ = workspace
    git = bundle.parent / "checkout"
    put(git / ".git", "gitdir: ../elsewhere\n")
    for target, match in (
        (git / "nested" / bundle.name, "Git checkout"),
        (source.checkout / bundle.name, "broker repository"),
    ):
        with pytest.raises(sync.SetupError, match=match):
            sync.export_setup(source, target, PASSPHRASE)
        assert not target.exists()
    junction = bundle.parent / "redirect"
    destination = bundle.parent / "actual"
    destination.mkdir()
    try:
        junction.symlink_to(destination, target_is_directory=True)
    except OSError:
        # Exercise the Windows attribute check even when symlink privileges are absent.
        junction.mkdir()
        assert_os = Path.lstat
        fake = type("ReparseStat", (), {
            "st_mode": junction.lstat().st_mode, "st_file_attributes": 0x400,
        })()
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Path, "lstat", lambda path: fake if path == junction else assert_os(path))
            with pytest.raises(sync.SetupError, match="reparse"):
                sync.export_setup(source, junction / bundle.name, PASSPHRASE)
    else:
        with pytest.raises(sync.SetupError, match="reparse"):
            sync.export_setup(source, junction / bundle.name, PASSPHRASE)
    assert not (destination / bundle.name).exists()


def test_dry_run_and_structured_merge(workspace):
    source, target, bundle, new = workspace
    registry(source)
    old_memory = source_memory(source)
    new_memory = target.claude_projects / sync._claude_bucket(new) / "memory"
    put(old_memory / "MEMORY.md", "# Foreign heading\n- [New label](./same.md)\n- [Added](add.md)\n",
        mtime=STAMP + 4_000_000_000)
    index = put(new_memory / "MEMORY.md", "# Local heading\r\n- [Old label](same.md)\r\n- [Local](local.md)\r\n")
    put(old_memory / "same.md", "Source topic", mtime=STAMP + 4_000_000_000)
    topic = put(new_memory / "same.md", "Destination topic")
    put(old_memory / "keep.md", "Older source")
    kept = put(new_memory / "keep.md", "Newer local", mtime=STAMP + 4_000_000_000)

    new_block = hierarchy_install._render_block("New managed body")
    old_block = hierarchy_install._render_block("Old managed body").replace("\n", "\r\n")
    for setting in sync.HOST_FILES.values():
        source_rule = getattr(hierarchy_install.HierarchyPaths(source.home, source.broker), setting)
        target_rule = getattr(hierarchy_install.HierarchyPaths(target.home, target.broker), setting)
        put(source_rule, f"Foreign heading\n{new_block}\n")
        put(target_rule, f"Local heading\r\n{old_block}\r\nLocal ending\r\n")
    put(source.broker / "projects/sample/map_config.json", {"git": {"repo": str(OLD)}, "areas": []})
    config = put(target.broker / "projects/sample/map_config.json", {
        "git": {"branches": ["local"]}, "exclude_globs": ["local"],
    })
    note_log = target.broker / "projects/sample/notes.jsonl"
    local_note = {"type": "note", "id": "local", "text": "Local note"}
    incoming_note = {"type": "note", "id": "incoming", "text": "Incoming note"}
    put(note_log, sync._dump_notes([local_note]))
    put(source.broker / "projects/sample/notes.jsonl", sync._dump_notes([incoming_note]))
    sync.export_setup(source, bundle, PASSPHRASE)
    initial = snapshot(target.home.parent)
    args = [f"{OLD}={new}"]
    plan = sync.import_setup(target, bundle, PASSPHRASE, args, dry_run=True)
    assert any(line.startswith("Backup ") for line in plan)
    assert any("same.conflict-" in line for line in plan)
    assert snapshot(target.home.parent) == initial
    sync.import_setup(target, bundle, PASSPHRASE, args)
    assert sync._native(index).read_bytes() == (
        b"# Local heading\r\n- [New label](./same.md)\r\n- [Local](local.md)\r\n- [Added](add.md)\r\n"
    )
    assert sync._native(topic).read_text() == "Source topic"
    assert sync._native(kept).read_text() == "Newer local"
    sidecars = {path.name: sync._native(path).read_text()
                for path in sync._children(new_memory) if ".conflict-" in path.name}
    assert {name.split(".")[0]: text for name, text in sidecars.items()} == {
        "same": "Destination topic", "keep": "Older source",
    }
    assert json.loads(config.read_text()) == {
        "git": {"repo": str(new), "branches": ["local"]}, "exclude_globs": ["local"], "areas": [],
    }
    assert [json.loads(line) for line in note_log.read_text().splitlines()] == [local_note, incoming_note]
    rules = hierarchy_install.HierarchyPaths(target.home, target.broker)
    for setting in sync.HOST_FILES.values():
        assert getattr(rules, setting).read_bytes() == (
            f"Local heading\r\n{new_block.replace(chr(10), chr(13) + chr(10))}\r\nLocal ending\r\n"
        ).encode()
    backup = next((target.broker / "setup-backups").iterdir())
    assert (backup / "rules/CLAUDE.md").read_bytes() == initial["home/.claude/CLAUDE.md".replace("/", os.sep)][0]
    final = snapshot(target.home.parent)
    sync.import_setup(target, bundle, PASSPHRASE, args)
    assert snapshot(target.home.parent) == final


@pytest.mark.parametrize("unsafe", [
    "memory/../../escape.md", "memory/bucket/..\\escape.md", "/absolute.md",
    "memory/bucket/topic.md:stream", "memory/bucket/COM1.md", "projects/sample/state.sqlite",
])
def test_traversal_and_outside_allowlist(workspace, unsafe):
    source, target, bundle, _ = workspace
    manifest = sync._export_manifest(source, False, [])
    manifest["files"].append({"name": unsafe, "mtime": STAMP, "text": "data", "root": None})
    bundle.write_bytes(sync._encrypt(manifest, PASSPHRASE))
    with pytest.raises(sync.SetupError, match="unsafe file name|outside the setup allowlist"):
        sync.import_setup(target, bundle, PASSPHRASE, [])
    assert not target.home.parent.exists()


def test_unregistered_memory_needs_source_root(workspace):
    source, _, bundle, _ = workspace
    put(source_memory(source) / "topic.md", "Notes")
    with pytest.raises(sync.SetupError, match="--project-root"):
        sync.export_setup(source, bundle, PASSPHRASE)
    sync.export_setup(source, bundle, PASSPHRASE, project_roots=[str(OLD)])
    assert envelope(bundle)["roots"] == [str(OLD)]


@pytest.fixture
def repository(workspace):
    source, _, bundle, _ = workspace
    repo = bundle.parent / "clone"
    repo.mkdir()
    git = lambda *args: sync._git(repo, *args)
    git("init", "-b", "main")
    git("config", "user.name", "Synthetic Test")
    git("config", "user.email", "test@example.invalid")
    git("commit", "--allow-empty", "-m", "Initial")
    sync.export_setup(source, bundle, PASSPHRASE)
    return source, repo, git


def test_push_requires_every_remote_to_be_private(repository, monkeypatch):
    source, repo, git = repository
    with pytest.raises(sync.SetupError, match="verified private"):
        sync.push_setup(source, repo, PASSPHRASE)
    git("remote", "add", "origin", "https://github.com/example/private")
    git("remote", "set-url", "--push", "origin", "git@github.com:example/public.git")
    real_process = sync._process
    calls = []

    def fake(command, cwd, **kwargs):
        if command[0] == "gh":
            calls.append(command[3])
            visibility = "PRIVATE" if command[3].endswith("/private") else "PUBLIC"
            return json.dumps({"visibility": visibility})
        return real_process(command, cwd, **kwargs)

    monkeypatch.setattr(sync, "_process", fake)
    with pytest.raises(sync.SetupError, match="verified private"):
        sync.push_setup(source, repo, PASSPHRASE)
    assert calls == ["github.com/example/private", "github.com/example/public"]
    assert not (repo / sync.BUNDLE_NAME).exists()
    git("remote", "set-url", "--push", "origin", "./local-only")
    with pytest.raises(sync.SetupError, match="verified private"):
        sync.push_setup(source, repo, PASSPHRASE)
    with pytest.raises(sync.SetupError, match="broker repository"):
        sync.push_setup(sync.Locations(source.home, source.broker, source.registry, repo), repo, PASSPHRASE)


def test_push_commits_only_encrypted_file_and_requires_confirmation(repository, monkeypatch):
    source, repo, git = repository
    git("remote", "add", "origin", "https://github.com/example/private.git")
    put(repo / "unrelated.txt", "Untracked")
    real_process = sync._process
    pushes = []

    def fake(command, cwd, **kwargs):
        if command[0] == "gh":
            assert command[1:] == ["repo", "view", "github.com/example/private", "--json", "visibility"]
            return json.dumps({"visibility": "PRIVATE"})
        if "push" in command:
            pushes.append(command)
            return ""
        return real_process(command, cwd, **kwargs)

    monkeypatch.setattr(sync, "_process", fake)
    command = sync.push_setup(source, repo, PASSPHRASE)
    assert "git push" in command and "refs/heads/main:refs/heads/main" in command
    assert not pushes
    assert git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").strip() == sync.BUNDLE_NAME
    assert git("rev-parse", f"HEAD:{sync.BUNDLE_NAME}").strip() == git(
        "hash-object", "--no-filters", "--", sync.BUNDLE_NAME
    ).strip()
    assert (repo / sync.BUNDLE_NAME).read_bytes() == source.cache.read_bytes()
    assert git("status", "--porcelain").strip() == "?? unrelated.txt"
    assert sync.push_setup(source, repo, PASSPHRASE, confirm_push=True) == "Pushed encrypted setup to origin"
    assert len(pushes) == 1


def test_push_gh_failures_leave_checkout_untouched(repository, monkeypatch):
    source, repo, git = repository
    git("remote", "add", "origin", "https://github.com/example/private.git")
    real_run = subprocess.run
    for exception in (FileNotFoundError, subprocess.TimeoutExpired):
        def fake(command, **kwargs):
            if command[0] == "gh":
                if exception is FileNotFoundError:
                    raise FileNotFoundError
                raise subprocess.TimeoutExpired(command, 10)
            return real_run(command, **kwargs)

        monkeypatch.setattr(subprocess, "run", fake)
        with pytest.raises(sync.SetupError, match="gh .*setup push"):
            sync.push_setup(source, repo, PASSPHRASE)
        assert not (repo / sync.BUNDLE_NAME).exists()
