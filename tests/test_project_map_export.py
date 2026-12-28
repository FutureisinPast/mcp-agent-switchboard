"""tests/test_project_map_export.py

Tests for project_map_export and project_map_viewer/viewer_template.html.
"""

from __future__ import annotations

import ctypes
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import project_map_events as pme  # noqa: E402
import project_map_export as pmx  # noqa: E402
import project_map_index as pmi  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))
    pme._WRITERS_CACHE.clear()


def _seed_sample_project(home: Path, project: str = "demo-proj") -> str:
    writer = pme.EventWriter(project=project, home=home, host="test-host")
    sha = "a1b2c3d4e5f678901234567890abcdef12345678"

    writer.append(
        "area.declared",
        {"name": "backend", "branch": "main", "description": "Backend services"},
        ts="2026-11-01T10:00:00Z",
    )
    writer.append(
        "issue.opened",
        {"title": "Fix auth flow", "area": "backend", "status": "open"},
        refs={"issue": "iss-1", "area": "backend"},
        ts="2026-11-01T10:05:00Z",
    )
    writer.append(
        "anchor.verified",
        {"anchor_kind": "file", "path": "src/api/auth/login.py"},
        refs={"issue": "iss-1", "area": "backend"},
        ts="2026-11-01T10:06:00Z",
    )
    writer.append(
        "anchor.verified",
        {"anchor_kind": "sym", "path": "src/api/auth/tokens.py", "qualname": "issue_token"},
        refs={"issue": "iss-1", "area": "backend"},
        ts="2026-11-01T10:07:00Z",
    )
    writer.append(
        "anchor.proposed",
        {"anchor_kind": "test", "test_id": "src/api/auth/test_login.py::test_ok"},
        refs={"issue": "iss-1", "area": "backend"},
        ts="2026-11-01T10:08:00Z",
    )
    writer.append(
        "attempt.started",
        {
            "model": "gpt-6",
            "effort": "high",
            "lane": "workhorse",
            "branch": "main",
            "goal": "Implement auth fix",
            "work_package_id": "WP-1",
        },
        refs={"attempt": "att-1", "issue": "iss-1", "area": "backend"},
        ts="2026-11-01T10:10:00Z",
    )
    writer.append(
        "attempt.finished",
        {
            "status": "completed",
            "result_commit": sha,
            "changed_files": ["src/api/auth/login.py", "src/api/auth/tokens.py"],
            "summary": "Patched token check",
            "risks": ["Low risk"],
        },
        refs={"attempt": "att-1", "area": "backend"},
        ts="2026-11-01T10:15:00Z",
    )
    writer.append(
        "commit.recorded",
        {
            "sha": sha,
            "branch": "main",
            "files": ["src/api/auth/login.py"],
            "message": "Fix auth flow",
        },
        refs={"attempt": "att-1", "area": "backend"},
        ts="2026-11-01T10:16:00Z",
    )
    writer.append(
        "decision.recorded",
        {"verdict": "approved", "summary": "Ship auth fix", "final_model": "astra"},
        refs={"decision": "dec-1", "issue": "iss-1", "attempt": "att-1", "area": "backend"},
        ts="2026-11-01T10:20:00Z",
    )
    writer.append(
        "handoff.stage",
        {"path": "docs/handoff.md", "anchor": "s1", "stage_kind": "deploy", "summary": "Ready"},
        refs={"attempt": "att-1", "commit": sha, "area": "backend"},
        ts="2026-11-01T10:25:00Z",
    )
    pmi.catch_up(project, home=home)
    return sha


def test_build_graph_aggregates_components_and_merges_links(tmp_path: Path) -> None:
    sha = _seed_sample_project(tmp_path)
    graph = pmx.build_graph("demo-proj", home=tmp_path, mode="local", component_depth=3)

    assert graph["meta"]["project"] == "demo-proj"
    assert graph["meta"]["mode"] == "local"
    assert graph["meta"]["truncated"] is False
    assert graph["meta"]["time_range"]["min"] == "2026-11-01T10:00:00Z"
    assert graph["meta"]["time_range"]["max"] == "2026-11-01T10:25:00Z"
    assert sum(graph["meta"]["counts"].values()) == len(graph["nodes"])

    node_ids = {n["id"] for n in graph["nodes"]}
    assert "component:src/api/auth" in node_ids
    assert not any(n["kind"] in ("file", "sym", "test") for n in graph["nodes"])

    # issue:iss-1 touched file + sym + test, all in src/api/auth -> merged weight 3
    touches = [
        l for l in graph["links"]
        if l["source"] == "issue:iss-1"
        and l["target"] == "component:src/api/auth"
        and l["kind"] == "touches"
    ]
    assert len(touches) == 1
    assert touches[0]["weight"] == 3

    # attempt:att-1 changed both login.py and tokens.py -> merged weight 2
    changed = [
        l for l in graph["links"]
        if l["source"] == "attempt:att-1"
        and l["target"] == "component:src/api/auth"
        and l["kind"] == "changed"
    ]
    assert len(changed) == 1
    assert changed[0]["weight"] == 2

    commit_node = next(n for n in graph["nodes"] if n["kind"] == "commit")
    assert commit_node["details"]["commit"] == sha[:7]


def test_demo_and_local_sanitising(tmp_path: Path) -> None:
    writer = pme.EventWriter(project="san-proj", home=tmp_path, host="h")
    sha = "fedcba9876543210fedcba9876543210fedcba98"
    hex_tok = "0123456789abcdef0123456789abcdef01234567"
    b64_tok = "QWxhZGRpbjpPcGVuU2VzYW1lU2VjcmV0MTIzNDU2Nzg="

    writer.append(
        "issue.opened",
        {
            "title": (
                f"Issue at C:\\Users\\someone\\secret\\app.py from 10.0.0.5 and 2001:db8::1 "
                f"by a@b.com tok={hex_tok} b64={b64_tok} SecretClient"
            ),
            "area": "Acmecorp/Core Platform",
            "text": "See \\Users\\alice\\notes and Acmecorp/Core Platform/core. Update CORE PLATFORM.",
        },
        refs={"issue": "iss-san", "area": "Acmecorp/Core Platform"},
        ts="2026-11-02T12:00:00Z",
    )
    writer.append(
        "anchor.verified",
        {"anchor_kind": "file", "path": "Acmecorp/Core Platform/services/billing/tax.py"},
        refs={"issue": "iss-san"},
        ts="2026-11-02T12:01:00Z",
    )
    writer.append(
        "anchor.verified",
        {"anchor_kind": "file", "path": "src/repo_rel/worker.py"},
        refs={"issue": "iss-san"},
        ts="2026-11-02T12:02:00Z",
    )
    writer.append(
        "commit.recorded",
        {"sha": sha, "files": ["src/repo_rel/worker.py"]},
        ts="2026-11-02T12:03:00Z",
    )
    writer.append(
        "note.linked",
        {"note_id": "n1", "summary": "Private salary note SecretClient"},
        ts="2026-11-02T12:04:00Z",
    )

    # Demo mode
    demo = pmx.build_graph(
        "san-proj",
        home=tmp_path,
        mode="demo",
        demo_aliases={"Acmecorp/Core Platform": "platform"},
        hide_terms=["SecretClient"],
    )
    demo_blob = json.dumps(demo)
    assert "someone" not in demo_blob
    assert "\\Users\\" not in demo_blob
    assert "10.0.0.5" not in demo_blob
    assert "2001:db8::1" not in demo_blob
    assert "a@b.com" not in demo_blob
    assert hex_tok not in demo_blob
    assert b64_tok not in demo_blob
    assert "secretclient" not in demo_blob.lower()
    assert "Acmecorp/Core Platform" not in demo_blob
    assert "core platform" not in demo_blob.lower()
    assert "platform" in demo_blob
    assert "<local>" in demo_blob
    assert "[ip]" in demo_blob
    assert "[email]" in demo_blob
    assert "[redacted]" in demo_blob
    assert "Private salary note" not in demo_blob

    commit_node = next(n for n in demo["nodes"] if n["kind"] == "commit")
    assert commit_node["id"] == f"commit:{sha[:7]}"
    assert commit_node["label"] == sha[:7]
    assert commit_node["details"]["commit"] == sha[:7]

    note_node = next(n for n in demo["nodes"] if n["kind"] == "note")
    assert note_node["label"] == "note (2026-11-02)"
    assert note_node["details"]["summary"] is None

    # Local mode: keeps repo-relative paths and skips aliases/hide_terms, still strips abs paths & secrets
    local = pmx.build_graph(
        "san-proj",
        home=tmp_path,
        mode="local",
        demo_aliases={"Acmecorp/Core Platform": "platform"},
        hide_terms=["SecretClient"],
    )
    local_blob = json.dumps(local)
    assert "component:src/repo_rel/worker.py" in local_blob
    assert "Acmecorp/Core Platform" in local_blob
    assert "CORE PLATFORM" in local_blob
    assert "SecretClient" in local_blob
    assert "C:\\Users\\someone" not in local_blob
    assert "10.0.0.5" not in local_blob
    assert "a@b.com" not in local_blob
    assert hex_tok not in local_blob
    assert b64_tok not in local_blob


def test_max_nodes_drops_low_degree_commit_and_component_first(tmp_path: Path) -> None:
    writer = pme.EventWriter(project="trunc-proj", home=tmp_path, host="h")
    writer.append("area.declared", {"name": "core"}, ts="2026-11-03T10:00:00Z")
    writer.append("issue.opened", {"title": "Keep issue", "area": "core"}, refs={"issue": "i1"}, ts="2026-11-03T10:01:00Z")
    writer.append("attempt.started", {"goal": "Keep attempt"}, refs={"attempt": "a1", "issue": "i1"}, ts="2026-11-03T10:02:00Z")

    # Add 5 commit nodes and 3 component paths with degree 0 or 1
    for i in range(5):
        writer.append(
            "commit.recorded",
            {"sha": f"{i:040x}", "message": f"c{i}"},
            ts=f"2026-11-03T10:1{i}:00Z",
        )
    for j in range(3):
        writer.append(
            "anchor.proposed",
            {"anchor_kind": "file", "path": f"mod{j}/sub/f.py"},
            ts=f"2026-11-03T10:2{j}:00Z",
        )
    # Give commit 4 higher degree (linked to 2 files)
    writer.append(
        "commit.recorded",
        {"sha": f"{4:040x}", "files": ["mod0/sub/f.py", "mod1/sub/f.py"], "message": "c4"},
        ts="2026-11-03T10:30:00Z",
    )

    graph = pmx.build_graph("trunc-proj", home=tmp_path, max_nodes=5)
    assert graph["meta"]["truncated"] is True
    assert len(graph["nodes"]) == 5
    kept_ids = {n["id"] for n in graph["nodes"]}
    assert "area:core" in kept_ids
    assert "issue:i1" in kept_ids
    assert "attempt:a1" in kept_ids
    # The high-degree commit/components survive before degree-0 commits/components
    assert f"commit:{4:040x}" in kept_ids


def test_build_graph_infers_area_from_distinct_direct_neighbours(tmp_path: Path) -> None:
    project = "area-votes"
    writer = pme.EventWriter(project=project, home=tmp_path, host="test-host")
    sha = "d" * 40
    path = "src/shared/worker.py"
    for attempt, area in (("a", "alpha"), ("b1", "beta"), ("b2", "beta")):
        refs = {"attempt": attempt, "area": area}
        started = {"goal": attempt, "allowed_files": [path]}
        if attempt != "b2":
            started["branch"] = "tie"
        writer.append("attempt.started", started, refs=refs)
        finished = {"status": "completed", "result_commit": sha}
        if attempt == "a":
            finished["changed_files"] = [path]
        writer.append("attempt.finished", finished, refs=refs)
    writer.append("commit.recorded", {"sha": sha, "branch": "unassigned"})

    graph = pmx.build_graph(project, home=tmp_path)
    areas = {n["id"]: n["area"] for n in graph["nodes"]}
    assert areas[f"commit:{sha}"] == "beta"
    assert areas["component:src/shared/worker.py"] == "beta"
    assert areas["branch:tie"] == "alpha"
    assert areas["attempt:a"] == "alpha"
    assert areas["branch:unassigned"] is None


def test_build_graph_large_demo_projection(tmp_path: Path) -> None:
    project = "large-demo"
    events_dir = tmp_path / "projects" / project / "events"
    events_dir.mkdir(parents=True)
    # Bulk-write valid events to avoid an fsync per event. Each of 3,000 commits
    # links to the shared branch and one of 1,999 distinct files.
    with (events_dir / "synthetic-1-1.jsonl").open("w", encoding="utf-8", newline="\n") as segment:
        for i in range(3000):
            event = {
                "v": pme.SCHEMA_VERSION,
                "id": f"synthetic-{i:04d}",
                "ts": "2026-11-03T10:00:00Z",
                "project": project,
                "type": "commit.recorded",
                "actor": {"host": "test-host"},
                "refs": {},
                "causes": [],
                "trust": "machine",
                "payload": {
                    "sha": f"{i:07x}" + "f" * 33,
                    "branch": "main",
                    "files": [f"src/module-{i % 1999:04d}/code.py"],
                },
            }
            segment.write(json.dumps(event) + "\n")
    pmi.catch_up(project, home=tmp_path)

    started = time.perf_counter()
    graph = pmx.build_graph(project, home=tmp_path, mode="demo", max_nodes=5000)
    elapsed = time.perf_counter() - started

    assert elapsed < 10, f"build_graph took {elapsed:.3f} s"
    assert len(graph["nodes"]) == 5000
    assert len(graph["links"]) == 6000
    assert graph["meta"]["truncated"] is False
    assert {n["id"]: n["degree"] for n in graph["nodes"]}["branch:main"] == 3000


def _make_fake_vendor(tmp_path: Path) -> Path:
    vdir = tmp_path / "vendor"
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "three-0.159.0.min.js").write_text("window.THREE = { REVISION: '159' };", encoding="utf-8")
    (vdir / "3d-force-graph-1.80.2.min.js").write_text("window.ForceGraph3D = function() {};", encoding="utf-8")
    return vdir


def test_write_viewer_script_injection_and_roundtrip(tmp_path: Path) -> None:
    writer = pme.EventWriter(project="xss-proj", home=tmp_path, host="h")
    hostile = "</script><script>alert(1)</script>"
    writer.append(
        "issue.opened",
        {"title": hostile, "area": "web"},
        refs={"issue": "iss-xss"},
        ts="2026-11-04T08:00:00Z",
    )
    vdir = _make_fake_vendor(tmp_path)
    out_html = tmp_path / "viewer.html"

    expected = pmx.build_graph("xss-proj", home=tmp_path, mode="local")
    res = pmx.write_viewer("xss-proj", out_html, mode="local", vendor_dir=vdir, home=tmp_path)
    assert res["path"] == str(out_html)
    assert res["nodes"] == len(expected["nodes"])
    assert res["links"] == len(expected["links"])

    html_text = out_html.read_text(encoding="utf-8")
    assert "</script><script>alert" not in html_text
    assert "window.THREE = { REVISION: '159' };" in html_text
    assert "window.ForceGraph3D = function() {};" in html_text
    assert not re.search(r"<script\b[^>]*\bsrc\s*=", html_text, re.IGNORECASE)

    m = re.search(r'<script id="map-data" type="application/json">(.*?)</script>', html_text, re.DOTALL)
    assert m is not None
    parsed = json.loads(m.group(1))
    assert parsed["areas"] == expected["areas"]
    assert parsed["nodes"] == expected["nodes"]
    assert parsed["links"] == expected["links"]
    assert parsed["meta"]["project"] == expected["meta"]["project"]
    assert parsed["meta"]["counts"] == expected["meta"]["counts"]
    assert parsed["meta"]["time_range"] == expected["meta"]["time_range"]
    assert parsed["meta"]["mode"] == expected["meta"]["mode"]
    assert parsed["meta"]["truncated"] == expected["meta"]["truncated"]


def test_viewer_template_structure_ids_and_no_innerhtml() -> None:
    tpl_path = REPO_ROOT / "project_map_viewer" / "viewer_template.html"
    tpl = tpl_path.read_text(encoding="utf-8")

    # Placeholders
    assert "/*__THREE__*/" in tpl
    assert "/*__FORCEGRAPH__*/" in tpl
    assert "__MAP_DATA__" in tpl

    # Security: never use innerHTML/outerHTML/insertAdjacentHTML
    assert "innerHTML" not in tpl
    assert "outerHTML" not in tpl
    assert "insertAdjacentHTML" not in tpl

    # Required 3D / UI constructs
    assert "d3Force(\"globe\"" in tpl or "d3Force('globe'" in tpl
    assert "THREE.SphereGeometry" in tpl
    assert "THREE.Points" in tpl
    assert "autoRotate" in tpl
    assert "cameraPosition" in tpl
    assert "DIRECT" in tpl
    assert "THROUGH LAYERS" in tpl
    assert "SAME AREA, DIFFERENT PART" in tpl
    assert "UNRELATED" in tpl
    assert "@media (max-width: 900px)" in tpl

    # Every getElementById referenced in JS exists as id="..." in HTML
    referenced_ids = set(re.findall(r'getElementById\(\s*["\']([A-Za-z0-9_-]+)["\']\s*\)', tpl))
    assert referenced_ids
    for elem_id in referenced_ids:
        assert f'id="{elem_id}"' in tpl, f"Missing element id={elem_id!r} in template"


def test_viewer_template_story_defaults_and_resize() -> None:
    tpl = (REPO_ROOT / "project_map_viewer" / "viewer_template.html").read_text(encoding="utf-8")
    assert '<label for="detail-select">Detail</label>' in tpl
    assert '<option value="story" selected>Story</option>' in tpl
    assert '<option value="full">Full</option>' in tpl
    story = re.search(r"const STORY_KINDS = new Set\((\[[^\]]*\])\)", tpl)
    assert story is not None
    assert set(json.loads(story.group(1))) == {"area", "topic", "issue", "handoff", "deploy", "attempt"}
    assert 'if (status === "refused" || status === "failed") return "attempt"' in tpl
    assert 'return "successful-attempts"' in tpl
    assert 'activeKinds: new Set(STORY_KINDS)' in tpl
    assert 'setKindChipState(kind, chip)' in tpl
    assert 'const width = container.clientWidth' in tpl
    assert 'const height = container.clientHeight' in tpl
    assert 'graph.width(width).height(height)' in tpl
    assert 'resizeGraph();' in tpl
    assert 'window.addEventListener("resize", resizeGraph)' in tpl


def test_cli_writes_file_and_warns_over_15mb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed_sample_project(tmp_path, project="cli-proj")
    out_file = tmp_path / "out" / "map.html"

    rc = pmx.main(["--project", "cli-proj", "--out", str(out_file), "--mode", "demo", "--home", str(tmp_path)])
    assert rc == 0
    assert out_file.is_file()
    captured = capsys.readouterr()
    assert str(out_file.stat().st_size) in captured.out
    assert "WARNING:" not in captured.err

    # Surface over-15 MB warning
    monkeypatch.setattr(pmx, "OVER_SIZE_WARN_BYTES", 100)
    out_warn = tmp_path / "out" / "warn.html"
    rc2 = pmx.main(["--project", "cli-proj", "--out", str(out_warn), "--mode", "local", "--home", str(tmp_path)])
    assert rc2 == 0
    captured2 = capsys.readouterr()
    assert "15 MB" in captured2.err
    assert "15 MB" in captured2.out


def test_write_viewer_three_isolation_and_order(tmp_path: Path) -> None:
    _seed_sample_project(tmp_path, project="iso-proj")
    vdir = _make_fake_vendor(tmp_path)
    out_html = tmp_path / "iso.html"

    pmx.write_viewer("iso-proj", out_html, mode="local", vendor_dir=vdir, home=tmp_path)
    html_text = out_html.read_text(encoding="utf-8")

    three_idx = html_text.find("window.THREE = { REVISION: '159' };")
    fg_idx = html_text.find("window.ForceGraph3D = function() {};")
    wrapper_assign_idx = html_text.find("window.THREE_VIEWER = window.THREE;")
    wrapper_delete_idx = html_text.find("delete window.THREE;", wrapper_assign_idx)

    assert three_idx != -1
    assert fg_idx != -1
    assert wrapper_assign_idx != -1
    assert wrapper_delete_idx != -1
    assert "__hadThree" in html_text
    assert "__prevThree" in html_text
    assert three_idx < wrapper_assign_idx < wrapper_delete_idx < fg_idx


def test_viewer_template_overlay_labels_and_readiness_hooks() -> None:
    tpl_path = REPO_ROOT / "project_map_viewer" / "viewer_template.html"
    tpl = tpl_path.read_text(encoding="utf-8")

    # Isolated window.THREE_VIEWER with defensive basic materials and per-object try/catch
    assert "window.THREE_VIEWER" in tpl
    assert "MeshBasicMaterial" in tpl
    assert "PointsMaterial" in tpl
    assert "MeshPhongMaterial" not in tpl
    assert "MeshLambertMaterial" not in tpl
    assert "SpriteMaterial" not in tpl
    assert "makeTextSprite" not in tpl

    sphere_idx = tpl.find("new THREE.SphereGeometry")
    points_idx = tpl.find("new THREE.Points(")
    assert sphere_idx != -1 and points_idx != -1
    assert tpl.rfind("try {", 0, sphere_idx) != -1
    assert tpl.find("catch", sphere_idx, points_idx) != -1
    assert tpl.rfind("try {", sphere_idx, points_idx) != -1
    assert tpl.find("catch", points_idx) != -1

    # HTML overlay labels via graph2ScreenCoords
    assert 'id="labels-layer"' in tpl
    assert "graph2ScreenCoords" in tpl
    assert "MAX_VISIBLE_LABELS = 60" in tpl
    assert "textContent" in tpl

    # Readiness signal and error capture
    assert 'id="pmap-status"' in tpl
    assert "pmapReady" in tpl
    assert "window.__pmapStatus" in tpl
    assert "window.onerror" in tpl
    assert "onEngineTick" in tpl


def _find_edge_browser() -> Path | None:
    env_browser = os.environ.get("PMAP_BROWSER")
    if env_browser:
        p = Path(env_browser)
        if p.is_file():
            return p
    default_edge = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    if default_edge.is_file():
        return default_edge
    return None


@pytest.mark.skipif(os.environ.get("PMAP_BROWSER_TEST") != "1", reason="Opt in with PMAP_BROWSER_TEST=1 to launch Edge")
def test_headless_edge_renders_synthetic_map_with_real_vendor(tmp_path: Path) -> None:
    browser = _find_edge_browser()
    if browser is None:
        pytest.skip("Microsoft Edge / PMAP_BROWSER not found")

    writer = pme.EventWriter(project="edge-synth", home=tmp_path, host="test-host")
    areas = ["api", "auth", "billing", "storage", "ui", "worker"]
    for idx, area in enumerate(areas):
        writer.append(
            "area.declared",
            {"name": area, "branch": "main", "description": f"{area} area"},
            ts=f"2026-11-05T08:00:{idx:02d}Z",
        )

    for i in range(20):
        area = areas[i % len(areas)]
        writer.append(
            "issue.opened",
            {"title": f"Topic {i}: {area} task", "area": area, "status": "open"},
            refs={"issue": f"iss-{i}", "area": area},
            ts=f"2026-11-05T08:01:{i:02d}Z",
        )

    for j in range(30):
        area = areas[j % len(areas)]
        issue_id = f"iss-{j % 20}"
        att_id = f"att-{j}"
        sha = f"{j + 1:040x}"
        writer.append(
            "attempt.started",
            {"model": "gpt-6", "effort": "high", "lane": "workhorse", "branch": "main", "goal": f"Run {j}"},
            refs={"attempt": att_id, "issue": issue_id, "area": area},
            ts=f"2026-11-05T08:02:{j:02d}Z",
        )
        writer.append(
            "attempt.finished",
            {"status": "completed", "result_commit": sha, "changed_files": [f"src/{area}/mod_{j % 4}.py"]},
            refs={"attempt": att_id, "area": area},
            ts=f"2026-11-05T08:03:{j:02d}Z",
        )
        writer.append(
            "commit.recorded",
            {"sha": sha, "branch": "main", "files": [f"src/{area}/mod_{j % 4}.py"], "message": f"Commit {j}"},
            refs={"attempt": att_id, "area": area},
            ts=f"2026-11-05T08:04:{j:02d}Z",
        )

    pmi.catch_up("edge-synth", home=tmp_path)

    out_html = tmp_path / "edge_viewer.html"
    real_vendor = REPO_ROOT / "project_map_viewer" / "vendor"
    res = pmx.write_viewer("edge-synth", out_html, mode="local", vendor_dir=real_vendor, home=tmp_path)
    assert res["nodes"] > 0

    user_data_dir = tmp_path / "edge-user-data"
    cmd = [
        str(browser),
        "--headless=new",
        "--noerrdialogs",
        "--disable-crash-reporter",
        "--disable-breakpad",
        "--use-angle=swiftshader",
        "--enable-unsafe-swiftshader",
        "--ignore-gpu-blocklist",
        f"--user-data-dir={user_data_dir}",
        "--virtual-time-budget=9000",
        "--dump-dom",
        out_html.resolve().as_uri(),
    ]
    set_error_mode = ctypes.windll.kernel32.SetErrorMode if os.name == "nt" else None
    sem_failcriticalerrors = 0x0001
    sem_nogpfaulterrorbox = 0x0002
    previous_mode = set_error_mode(sem_failcriticalerrors | sem_nogpfaulterrorbox) if set_error_mode else 0
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
    finally:
        if set_error_mode is not None:
            set_error_mode(previous_mode)
    assert proc.returncode == 0, f"Edge exited {proc.returncode}: {proc.stderr}"

    dom = proc.stdout
    m = re.search(r'<pre id="pmap-status"[^>]*>(.*?)</pre>', dom, re.DOTALL)
    assert m is not None, f"Missing #pmap-status in dumped DOM; stderr={proc.stderr!r}"
    status = json.loads(html.unescape(m.group(1)))
    assert status["ready"] is True, f"Unexpected status: {status}; stderr={proc.stderr!r}"
    assert status["nodes"] > 0
    assert status["links"] > 0
    assert status["errors"] == []
    assert 'data-pmap-ready="1"' in dom
    assert 'id="fallback-panel" aria-label="2D Fallback View" class="visible"' not in dom
    assert "area-label" in dom
    label_count = len(re.findall(r'class="node-label\b', dom))
    assert 0 < label_count <= 60
