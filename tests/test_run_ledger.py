"""Run tickets and decisions land in the project map once, with every key kept."""

import json

import pytest

import project_map
import project_map_events as pme
import run_ledger as rl

PROJECT = "ledger-project"


@pytest.fixture
def home(tmp_path):
    pme.get_writer(PROJECT, home=tmp_path).append("area.declared", {"name": "core"})
    return tmp_path


@pytest.fixture
def dropped(monkeypatch):
    seen = []
    real = project_map.record

    def spy(*args, **kwargs):
        res = real(*args, **kwargs)
        seen.append(res["dropped_keys"])
        return res

    monkeypatch.setattr(project_map, "record", spy)
    return seen


def _events(home, kind):
    evs = project_map.timeline(PROJECT, limit=100, home=home)["events"]
    return [e for e in evs if e["type"] == kind]


def _open(home, **kw):
    args = dict(project=PROJECT, lane="workhorse", model="claude-sonnet-5-5", home=home)
    args.update(kw)
    return rl.open_run(**args)


def test_open_close_write_once_with_all_keys(home, dropped):
    t = _open(
        home,
        request_id="r1",
        receipt="rc1",
        work_package_id="WP-1",
        effort="high",
        surface="cli",
        task_kind="implementation",
        goal="g",
        allowed_files=["a.py"],
        host="claude",
        why="cheap lane",
    )
    assert t == "run-r1"
    assert _open(home, request_id="r1") == t
    out = rl.close_run(
        t,
        status="completed",
        why="ok",
        why_not="no fallback",
        observed_model="claude-sonnet-5-5-20260101",
        observed_effort="high",
        attestation="role-file",
        fallback="none",
        checks=[{"command": "pytest", "status": "passed"}],
        summary="done",
        error="e",
        changed_files=["a.py"],
        home=home,
    )
    assert out["status"] == "completed" and out["lane"] == "workhorse"
    assert rl.close_run(t, status="completed", home=home) is None
    assert dropped == [[], []]
    started, finished = _events(home, "attempt.started"), _events(home, "attempt.finished")
    assert len(started) == 1 and len(finished) == 1
    assert started[0]["payload"]["ticket"] == t and started[0]["payload"]["why"] == "cheap lane"
    assert started[0]["payload"]["host"] == "claude"
    assert set(finished[0]["payload"]) == set(out)


def test_observed_model_mismatch_rejected(home):
    t = _open(home, agent_id="a1")
    assert t == "native-a1"
    out = rl.close_run(t, status="completed", observed_model="gpt-6.2-sol", home=home)
    assert out["status"] == "rejected"
    assert "gpt-6.2-sol" in out["why"] and "claude-sonnet-5-5" in out["why"]


def test_regression_names_earlier_ticket(home):
    t1 = _open(home, request_id="a")
    rl.close_run(t1, status="completed", checks=[{"command": "pytest", "status": "passed"}], home=home)
    t2 = _open(home, request_id="b")
    out = rl.close_run(t2, status="failed", checks=[{"command": "pytest", "status": "failed"}], home=home)
    assert out["regressions"] == [{"check": "pytest", "last_passed": t1}]


def test_sweep_orphans(home):
    t = _open(home, request_id="old")
    assert rl.sweep_orphans(now=10**12, home=home) == [t]
    assert rl.sweep_orphans(now=10**12, home=home) == []
    fin = _events(home, "attempt.finished")[0]["payload"]
    assert fin["status"] == "orphaned" and "no finish event within 6 h" in fin["why"]


def test_unresolved_project_returns_none(home):
    assert rl.open_run(project="no-such-project-zzz", lane="reader", home=home) is None
    assert rl.open_run(project="", lane="reader", home=home) is None


def test_find_and_link(home):
    t = _open(home, request_id="rq", agent_id="ag")
    assert rl.find(agent_id="ag", home=home) == t
    assert rl.find(request_id="rq", home=home) == t
    assert rl.find(receipt="x", home=home) is None
    assert rl.link(t, receipt="x", home=home) is True
    assert rl.find(receipt="x", home=home) == t


def test_decision_recorded_once(home):
    kw = dict(
        project=PROJECT,
        work_package_id="WP-9",
        options=["a", "b"],
        questions=["q"],
        evaluator_verdict="ok",
        why_not="b is slower",
        verdict="A",
        final_model="gpt-6.2-astra",
        home=home,
    )
    d = rl.record_decision(**kw)
    assert d.startswith("decision-WP-9-")
    assert rl.record_decision(**kw) == d
    evs = _events(home, "decision.recorded")
    assert len(evs) == 1
    assert evs[0]["payload"]["why_not"] == "b is slower" and evs[0]["payload"]["options"] == ["a", "b"]


@pytest.mark.parametrize(
    "req,obs,ok",
    [
        ("", "anything", True),
        ("sonnet", "claude-sonnet-5-5", True),
        ("hydrogen", "gemini-3.5-hydrogen-high", True),
        ("sonnet", "claude-opus-5-5", False),
        ("claude-sonnet-5-5", "claude-sonnet-5-5-20260101", True),
        ("claude-sonnet-5-5", "claude-sonnet-5-5[1m]", True),
        ("gpt-6.2-sol-high", "gpt-6.2-sol", True),
        ("claude-sonnet-5-5", "claude-opus-5-5", False),
        ("claude-sonnet-5-5", "claude-sonnet-5-4", False),
        ("gpt-6.2-sol", "gpt-6.1-sol", False),
    ],
)
def test_model_matches(req, obs, ok):
    assert rl.model_matches(req, obs) is ok


def test_internal_error_returns_none(home, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(project_map, "record", boom)
    assert _open(home, request_id="e") is None
    assert rl.record_decision(project=PROJECT, work_package_id="W", verdict="v", home=home) is None
    assert rl.find(request_id="e", home=home) is None


def test_decision_in_second_project_is_recorded(home):
    other = "ledger-project-two"
    pme.get_writer(other, home=home).append("area.declared", {"name": "core"})
    kw = dict(work_package_id="WP-9", verdict="A", final_model="gpt-6.2-astra", home=home)
    d1 = rl.record_decision(project=PROJECT, **kw)
    d2 = rl.record_decision(project=other, **kw)
    assert d1 and d2 and d1 != d2
    assert rl.record_decision(project=other, **kw) == d2
    assert len(_events(home, "decision.recorded")) == 1
    other_evs = project_map.timeline(other, limit=100, home=home)["events"]
    assert len([e for e in other_evs if e["type"] == "decision.recorded"]) == 1


def test_sweep_skips_entries_without_numeric_ts(home):
    old = _open(home, request_id="old")
    path = home / "run-ledger" / "open.json"
    opened = json.loads(path.read_text(encoding="utf-8"))
    for name, ts in [("missing", None), ("null", None), ("str", "12"), ("bool", True)]:
        entry = dict(opened[old], ticket=f"bad-{name}")
        if name == "missing":
            del entry["ts"]
        else:
            entry["ts"] = ts
        opened[f"bad-{name}"] = entry
    path.write_text(json.dumps(opened), encoding="utf-8")
    assert rl.sweep_orphans(now=10**12, home=home) == [old]
    left = json.loads(path.read_text(encoding="utf-8"))
    assert set(left) == {f"bad-{n}" for n in ("missing", "null", "str", "bool")}


def test_failed_record_keeps_regression_baseline(home, monkeypatch):
    t1 = _open(home, request_id="a")
    rl.close_run(t1, status="completed", checks=[{"command": "pytest", "status": "passed"}], home=home)
    t2 = _open(home, request_id="b")
    real = project_map.record
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("write failed")
        return real(*args, **kwargs)

    monkeypatch.setattr(project_map, "record", flaky)
    failed = [{"command": "pytest", "status": "failed"}]
    assert rl.close_run(t2, status="failed", checks=failed, home=home) is None
    stored = json.loads((home / "run-ledger" / "checks.json").read_text(encoding="utf-8"))
    assert stored[PROJECT]["pytest"] == {"status": "passed", "ticket": t1}
    out = rl.close_run(t2, status="failed", checks=failed, home=home)
    assert out["regressions"] == [{"check": "pytest", "last_passed": t1}]


def test_close_run_records_usage_and_drops_non_int_fields(home):
    t = _open(home, request_id="u1")
    out = rl.close_run(
        t,
        status="completed",
        usage={
            "input_tokens": 10,
            "output_tokens": 5,
            "cache_read_input_tokens": 3,
            "cache_creation_input_tokens": None,
            "total_tokens": "15",
            "cost_usd": 1,
            "bogus": True,
        },
        home=home,
    )
    assert out["usage"] == {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 3}
    assert _events(home, "attempt.finished")[0]["payload"]["usage"] == out["usage"]
    t2 = _open(home, request_id="u2")
    assert "usage" not in rl.close_run(t2, status="completed", usage={"input_tokens": "x"}, home=home)


def test_resolve_project_treats_existing_dir_as_cwd(tmp_path, monkeypatch):
    import run_ledger

    calls = []

    def fake(project, title, cwd, home):
        calls.append((project, cwd))
        return ("proj-from-cwd", None, []) if cwd else (None, None, [])

    monkeypatch.setattr(run_ledger.project_map, "_resolve_intake_project", fake)
    assert run_ledger._resolve_project(str(tmp_path), None) == "proj-from-cwd"
    assert calls[0] == (None, str(tmp_path))
    calls.clear()
    assert run_ledger._resolve_project("some-name", None) is None
    assert calls == [("some-name", None)]
