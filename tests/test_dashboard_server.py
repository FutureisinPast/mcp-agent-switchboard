"""Tests for dashboard_server HTTP security, API contracts, and CLI routing."""

from __future__ import annotations

import copy
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

import agent_broker_entry
import agent_broker_mcp
import dashboard_server
import labour_mix
import owner_settings

FIXED_TOKEN = "test-fixed-dashboard-token-123456"


@pytest.fixture(autouse=True)
def _clear_settings_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    owner_settings.clear_cache()
    dashboard_server._reset_codex_discovery_for_tests()
    monkeypatch.setattr(agent_broker_mcp, "discover_codex_models", lambda: [])
    yield
    thread = dashboard_server._CODEX_DISCOVERY_THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)
    dashboard_server._reset_codex_discovery_for_tests()
    owner_settings.clear_cache()


@pytest.fixture()
def running_server(tmp_path: Path):
    if getattr(sys, "_gfy_guard", False):
        pytest.skip("gfy_adapter network guard active in this process")
    server = dashboard_server.make_server(tmp_path, FIXED_TOKEN, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, tmp_path, server.server_address[1]
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | str | None = None,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    payload = body.encode("utf-8") if isinstance(body, str) else body
    req_headers = dict(headers or {})
    if payload is not None and "Content-Length" not in req_headers:
        req_headers["Content-Length"] = str(len(payload))
    req_headers.setdefault("Connection", "close")
    head = "\r\n".join(
        [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in req_headers.items())]
    ) + "\r\n\r\n"
    raw = head.encode("ascii") + (payload or b"")
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(raw)
        resp = http.client.HTTPResponse(sock)
        try:
            resp.begin()
            return resp.status, resp.headers, resp.read()
        finally:
            resp.close()


def _auth_headers(port: int, *, origin: str | None = None, content_type: str | None = None) -> dict[str, str]:
    headers = {
        "Host": f"127.0.0.1:{port}",
        "X-Switchboard-Token": FIXED_TOKEN,
    }
    if origin is not None:
        headers["Origin"] = origin
    if content_type is not None:
        headers["Content-Type"] = content_type
    return headers


def test_security_host_token_origin_content_type_size_and_paths(
    running_server, capsys: pytest.CaptureFixture[str]
) -> None:
    server, _home, port = running_server

    # Wrong Host -> 403
    status, _hdrs, _body = _request(port, "GET", "/", headers={"Host": "evil.example:80"})
    assert status == 403
    status, _hdrs, _body = _request(port, "GET", "/", headers={"Host": f"127.0.0.1:{port + 1}"})
    assert status == 403

    # localhost Host works
    status, _hdrs, _body = _request(port, "GET", "/", headers={"Host": f"localhost:{port}"})
    assert status == 200

    # Missing or wrong token on /api/ -> 401
    status, _hdrs, _body = _request(port, "GET", "/api/state", headers={"Host": f"127.0.0.1:{port}"})
    assert status == 401
    status, _hdrs, _body = _request(
        port,
        "GET",
        "/api/state",
        headers={"Host": f"127.0.0.1:{port}", "X-Switchboard-Token": "wrong-token"},
    )
    assert status == 401

    # POST without Origin or wrong Origin -> 403
    valid_json = json.dumps({"expected_revision": 0, "settings": owner_settings.default_settings()})
    status, _hdrs, _body = _request(
        port,
        "POST",
        "/api/settings",
        headers=_auth_headers(port, content_type="application/json"),
        body=valid_json,
    )
    assert status == 403
    status, _hdrs, _body = _request(
        port,
        "POST",
        "/api/settings",
        headers=_auth_headers(port, origin="http://evil.example", content_type="application/json"),
        body=valid_json,
    )
    assert status == 403

    # Wrong Content-Type -> 415
    status, _hdrs, _body = _request(
        port,
        "POST",
        "/api/settings",
        headers=_auth_headers(
            port,
            origin=f"http://127.0.0.1:{port}",
            content_type="text/plain",
        ),
        body=valid_json,
    )
    assert status == 415

    # Oversize body -> 413
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("POST", "/api/settings", skip_host=True)
        for key, value in _auth_headers(
            port,
            origin=f"http://127.0.0.1:{port}",
            content_type="application/json",
        ).items():
            conn.putheader(key, value)
        conn.putheader("Content-Length", str(dashboard_server.MAX_BODY_BYTES + 1))
        conn.endheaders()
        status = conn.getresponse().status
    finally:
        conn.close()
    assert status == 413

    # Unknown paths -> 404
    status, _hdrs, _body = _request(port, "GET", "/unknown", headers={"Host": f"127.0.0.1:{port}"})
    assert status == 404
    status, _hdrs, _body = _request(port, "GET", "/api/unknown", headers=_auth_headers(port))
    assert status == 404
    status, _hdrs, _body = _request(
        port,
        "POST",
        "/api/unknown",
        headers=_auth_headers(
            port,
            origin=f"http://127.0.0.1:{port}",
            content_type="application/json",
        ),
        body="{}",
    )
    assert status == 404

    # GET on mutation endpoint never changes state
    status, _hdrs, _body = _request(port, "GET", "/api/settings", headers=_auth_headers(port))
    assert status == 405
    assert not (server.home / owner_settings.SETTINGS_FILE).exists()

    # POST on read-only /api/state returns 405
    status, _hdrs, _body = _request(
        port,
        "POST",
        "/api/state",
        headers=_auth_headers(port, origin=f"http://127.0.0.1:{port}", content_type="application/json"),
        body="{}",
    )
    assert status == 405

    # Server binds strictly to loopback
    assert server.server_address[0] == "127.0.0.1"

    # log_message never prints headers or the token
    err = capsys.readouterr().err
    assert FIXED_TOKEN not in err
    assert "X-Switchboard-Token" not in err


def test_get_root_csp_nonce_and_no_external_urls(running_server) -> None:
    server, _home, port = running_server
    status, hdrs, body = _request(port, "GET", "/", headers={"Host": f"127.0.0.1:{port}"})
    assert status == 200
    html = body.decode("utf-8")

    csp = hdrs.get("Content-Security-Policy", "")
    assert f"script-src 'nonce-{server.nonce}'" in csp
    assert f"style-src 'nonce-{server.nonce}'" in csp
    assert "default-src 'none'" in csp
    assert "connect-src 'self'" in csp
    assert "img-src data:" in csp
    assert "base-uri 'none'" in csp
    assert "form-action 'none'" in csp
    assert "frame-ancestors 'none'" in csp

    assert hdrs.get("X-Content-Type-Options") == "nosniff"
    assert hdrs.get("Referrer-Policy") == "no-referrer"
    assert hdrs.get("Cache-Control") == "no-store"

    assert f'<style nonce="{server.nonce}">' in html
    assert f'<script nonce="{server.nonce}">' in html
    assert "http://" not in html
    assert "https://" not in html
    assert "location.hash" in html
    assert "X-Switchboard-Token" in html
    assert "Final verdict" in html
    assert "blank = no limit, 0 = blocked" in html
    assert 'id="review-container"' in html
    assert 'id="decision-container"' in html
    assert not re.search(r"<script(?![^>]*nonce=)", html)


def test_get_state_shape_and_cached_antigravity_models(running_server) -> None:
    _server, home, port = running_server

    # Seed cached catalog, one labour assignment, and one expensive call
    (home / "antigravity-models.json").write_text(
        json.dumps({"slugs": ["gemini-4-hydrogen-high", "gemini-3.8-flash-high"]}),
        encoding="utf-8",
    )
    slots = owner_settings.default_settings()["labour_mix"]["hosts"]["claude"]
    labour_mix.assign(home, "claude", slots, 0, "wp-1", "sess-1")
    labour_mix.record_expensive_call(home, "neon")

    status, _hdrs, body = _request(port, "GET", "/api/state", headers=_auth_headers(port))
    assert status == 200
    data = json.loads(body.decode("utf-8"))

    assert data["configured"] is False
    assert data["revision"] == 0
    assert data["defaults"] == owner_settings.default_settings()
    assert data["settings"] == data["defaults"]
    assert data["settings"]["schema"] == 2
    assert data["shares"]["labour"]["claude"] == {"hydrogen": 1}
    assert data["shares"]["labour"]["codex"] == {}
    assert data["shares"]["labour"]["gemini"] == {}
    assert set(data["shares"]["review"]) == {"claude", "codex", "gemini"}
    assert set(data["shares"]["decision"]) == {
        f"{c}:{s}"
        for c in ("bounded", "architecture", "critical")
        for s in ("evaluator", "verdict")
    }
    assert data["expensive_usage"] == {"neon": 1, "carbon": 0}
    options = data["options"]
    assert options["hosts"] == ["claude", "codex", "gemini"]
    assert options["efforts"] == {
        "antigravity": ["low", "medium", "high", "xhigh"],
        "codex": ["low", "medium", "high", "xhigh", "max"],
        "claude": ["low", "medium", "high", "xhigh", "max"],
    }
    models = options["models"]
    ag_labour = ["hydrogen", "flash"]
    assert models["labour"] == {
        "antigravity": ag_labour,
        "native": ["reader", "workhorse"],
        "codex": ["astra", "sol", "luna"],
        "claude": ["haiku", "sonnet", "opus", "fable"],
    }
    assert models["review"] == {
        "antigravity": [*ag_labour, "neon"],
        "native": ["workhorse"],
        "codex": ["astra", "sol", "luna"],
        "claude": ["haiku", "sonnet", "opus", "fable"],
    }
    assert models["evaluator"] == {
        "agents": ["auto", "off", "antigravity", "codex", "claude"],
        "antigravity": ["neon", "carbon"],
        "codex": ["astra", "sol", "luna"],
        "claude": ["sonnet", "opus"],
    }
    assert models["verdict"] == {
        "codex": ["astra", "sol", "luna"],
        "claude": ["opus", "fable"],
    }
    for lane in ("labour", "review"):
        assert "carbon" not in models[lane]["antigravity"]
        assert "astra" not in models[lane]["antigravity"]
    assert "neon" not in models["labour"]["antigravity"]
    labels = options["labels"]
    assert labels["codex:luna"] == "Codex Luna (newest)"
    assert labels["codex:sol"] == "Codex Sol (newest)"
    assert labels["codex:astra"] == "Codex Astra (newest, decision tier)"
    assert labels["claude:opus"] == "Claude Opus"
    assert labels["antigravity:neon"] == "Gemini Neon (newest)"
    assert labels["antigravity:hydrogen"] == "Gemini Hydrogen (newest)"
    assert labels["antigravity:flash"] == "Gemini Flash (newest)"
    assert labels["native:workhorse"] == "Native workhorse (Sonnet / Sol)"
    assert labels["auto"] == "Automatic"
    assert labels["off"] == "No evaluator"
    assert options["native_models"] == {
        "labour": {
            "claude": ["reader", "workhorse", "opus", "fable"],
            "codex": ["reader", "workhorse"],
            "gemini": [],
        },
        "review": {
            "claude": ["reader", "workhorse", "opus", "fable"],
            "codex": ["reader", "workhorse"],
            "gemini": [],
        },
    }
    assert options["native_labels"] == {
        "claude": {
            "native:reader": "Claude Haiku (this host, native)",
            "native:workhorse": "Claude Sonnet (this host, native)",
            "native:opus": "Claude Opus (this host, native)",
            "native:fable": "Claude Fable (this host, native)",
        },
        "codex": {
            "native:reader": "Codex Luna (this host, native)",
            "native:workhorse": "Codex Sol (this host, native)",
        },
        "gemini": {},
    }


def test_post_settings_save_conflict_and_validation_error(running_server) -> None:
    _server, home, port = running_server
    post_headers = _auth_headers(
        port,
        origin=f"http://localhost:{port}",
        content_type="application/json",
    )

    new_settings = copy.deepcopy(owner_settings.default_settings())
    new_settings["labour_mix"]["hosts"]["claude"] = [
        {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen",
         "effort": "high", "role": "workhorse", "percent": 50},
        {"id": "codex-sol", "agent": "codex", "model": "sol",
         "effort": "medium", "percent": 50},
    ]
    new_settings["decision"]["bounded"]["verdicts"] = [
        {"id": "astra", "agent": "codex", "model": "astra", "effort": "high", "percent": 50},
        {"id": "claude-opus", "agent": "claude", "model": "opus", "effort": "high", "percent": 50},
    ]

    status, _hdrs, body = _request(
        port,
        "POST",
        "/api/settings",
        headers=post_headers,
        body=json.dumps({"expected_revision": 0, "settings": new_settings}),
    )
    assert status == 200
    res = json.loads(body.decode("utf-8"))
    assert res["ok"] is True
    assert res["state"]["configured"] is True
    assert res["state"]["revision"] == 1
    saved = res["state"]["settings"]
    assert saved["labour_mix"]["hosts"]["claude"][1]["agent"] == "codex"
    assert saved["decision"]["bounded"]["verdicts"][1]["model"] == "opus"
    assert (home / owner_settings.SETTINGS_FILE).is_file()

    # Stale expected_revision -> 409
    status, _hdrs, body = _request(
        port,
        "POST",
        "/api/settings",
        headers=post_headers,
        body=json.dumps({"expected_revision": 0, "settings": new_settings}),
    )
    assert status == 409
    conflict = json.loads(body.decode("utf-8"))
    assert conflict["current_revision"] == 1
    assert "conflict" in conflict["error"].lower()

    # Host total 90 -> 400 with 'must be 100'
    bad_settings = copy.deepcopy(res["state"]["settings"])
    bad_settings["labour_mix"]["hosts"]["claude"][1]["percent"] = 10
    status, _hdrs, body = _request(
        port,
        "POST",
        "/api/settings",
        headers=post_headers,
        body=json.dumps({"expected_revision": 1, "settings": bad_settings}),
    )
    assert status == 400
    err_data = json.loads(body.decode("utf-8"))
    assert any("must be 100" in err for err in err_data["errors"])

    # Review list total 90 -> 400 with 'must be 100'
    bad_review = copy.deepcopy(res["state"]["settings"])
    bad_review["review_mix"]["hosts"]["claude"][0]["percent"] = 90
    status, _hdrs, body = _request(
        port,
        "POST",
        "/api/settings",
        headers=post_headers,
        body=json.dumps({"expected_revision": 1, "settings": bad_review}),
    )
    assert status == 400
    assert any("must be 100" in err for err in json.loads(body.decode("utf-8"))["errors"])


def _post(port: int, path: str, payload: object, *, raw: str | None = None):
    status, _hdrs, body = _request(
        port,
        "POST",
        path,
        headers=_auth_headers(
            port, origin=f"http://127.0.0.1:{port}", content_type="application/json"
        ),
        body=raw if raw is not None else json.dumps(payload),
    )
    return status, json.loads(body.decode("utf-8"))


def test_main_refuses_child_and_non_tty_and_runs_with_no_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Non-TTY stdin -> 2
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert dashboard_server.main([], home=tmp_path) == 2
    assert "dashboard needs an interactive terminal; run it yourself" in capsys.readouterr().err

    # A fake isatty() alone is not a console (Windows reports NUL as a TTY)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    assert dashboard_server.main([], home=tmp_path) == 2
    capsys.readouterr()

    # AGENT_BROKER_CHILD=1 -> 2 even with a console
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: True)
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    assert dashboard_server.main([], home=tmp_path) == 2
    assert capsys.readouterr().err.strip() != ""
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)

    # Normal run with --no-browser and idle timeout exits 0, token only in fragment
    monkeypatch.setattr(dashboard_server, "IDLE_TIMEOUT_SECONDS", 0.05)
    with mock.patch("dashboard_server.webbrowser.open") as browser_open:
        rc = dashboard_server.main(["--no-browser"], home=tmp_path)
    assert rc == 0
    browser_open.assert_not_called()
    printed_url = capsys.readouterr().out.strip()
    assert printed_url.startswith("http://127.0.0.1:")
    assert "/#t=" in printed_url
    assert "?t=" not in printed_url

    # Ctrl+C (KeyboardInterrupt) opens browser by default and exits 0
    fake_server = mock.MagicMock()
    fake_server.server_address = ("127.0.0.1", 54321)
    fake_server.last_api_activity = None
    fake_server.serve_forever.side_effect = KeyboardInterrupt
    with (
        mock.patch("dashboard_server.make_server", return_value=fake_server),
        mock.patch("dashboard_server.webbrowser.open") as browser_open,
    ):
        rc = dashboard_server.main([], home=tmp_path)
    assert rc == 0
    opened_url = capsys.readouterr().out.strip()
    browser_open.assert_called_once_with(opened_url)
    fake_server.server_close.assert_called_once()


def test_entry_routing_and_settings_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    doc = agent_broker_entry.__doc__ or ""
    assert "dashboard" in doc
    assert "settings" in doc

    monkeypatch.setenv("AGENT_BROKER_HOME", str(tmp_path))

    # settings show when unconfigured
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "settings", "show"])
    assert agent_broker_entry.run() == 0
    assert capsys.readouterr().out.strip() == "not configured"

    # settings show when configured (ensure_ascii=True)
    owner_settings.save(tmp_path, owner_settings.default_settings(), expected_revision=0)
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "settings", "show"])
    assert agent_broker_entry.run() == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["revision"] == 1

    # Any other settings subcommand -> 2
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "settings", "set"])
    assert agent_broker_entry.run() == 2
    assert "change settings in the dashboard" in capsys.readouterr().err

    # dashboard routes through agent_broker_entry
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "dashboard", "--no-browser"])
    with mock.patch("dashboard_server.main", return_value=0) as dash_main:
        assert agent_broker_entry.run() == 0
    dash_main.assert_called_once_with(["--no-browser"])


def test_http_suite_in_clean_subprocess_when_network_guarded() -> None:
    if not getattr(sys, "_gfy_guard", False):
        pytest.skip("gfy_adapter network guard not active in this process")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", __file__, "-q", "-p", "no:cacheprovider"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        env=os.environ.copy(),
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    assert proc.returncode == 0, (
        f"subprocess pytest failed (rc={proc.returncode}):\n{output[-2000:]}"
    )


def test_antigravity_catalog_collapses_effort_suffixes_and_formats_labels(
    tmp_path: Path,
) -> None:
    (tmp_path / "antigravity-models.json").write_text(
        json.dumps(
            {
                "slugs": [
                    "gemini-3.8-flash-low",
                    "gemini-4-hydrogen-minimal",
                    "gemini-4-hydrogen-high",
                    "gemini-4-hydrogen-xhigh",
                    "gemini-3.1-pro-low",
                    "gemini-3.1-pro-high",
                    "gemini-4-argon-medium",
                    "gemini-4-neon-xhigh",
                    "gemini-4-carbon-max",
                    "gemini-4-astra-high",
                    "claude-sonnet-4-6",
                    "gpt-oss-120b-medium",
                    "gpt-oss-120b-high",
                ]
            }
        ),
        encoding="utf-8",
    )

    options = dashboard_server.build_state(tmp_path)["options"]
    models = options["models"]
    labels = options["labels"]

    suffix_re = re.compile(r"-(?:minimal|low|medium|high|xhigh|max)$", re.IGNORECASE)
    for opt_list in (
        options["antigravity_models"],
        models["labour"]["antigravity"],
        models["review"]["antigravity"],
        models["evaluator"]["antigravity"],
    ):
        assert all(not suffix_re.search(slug) for slug in opt_list), opt_list

    assert models["labour"]["antigravity"] == [
        "hydrogen",
        "flash",
        "pro",
        "argon",
        "claude-sonnet-4-6",
        "gpt-oss-120b",
    ]
    assert models["review"]["antigravity"] == [
        "hydrogen",
        "flash",
        "pro",
        "argon",
        "neon",
        "claude-sonnet-4-6",
        "gpt-oss-120b",
    ]
    assert labels["antigravity:hydrogen"] == "Gemini Hydrogen (newest)"
    assert labels["antigravity:flash"] == "Gemini Flash (newest)"
    assert labels["antigravity:pro"] == "Gemini Pro (newest)"
    assert labels["antigravity:argon"] == "Gemini Argon (newest)"
    assert labels["antigravity:neon"] == "Gemini Neon (newest)"
    assert labels["antigravity:carbon"] == "Gemini Carbon (newest)"
    assert labels["antigravity:claude-sonnet-4-6"] == "claude-sonnet-4-6 (via Antigravity)"
    assert labels["antigravity:gpt-oss-120b"] == "gpt-oss-120b (via Antigravity)"


def test_codex_discovery_background_thread_nonblocking_dedup_once_and_safe_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()
    calls = 0

    def fake_discover() -> list[dict[str, str]]:
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5.0)
        return [
            {"id": "SOL", "display": "Should Dedup Sol", "source": "codex-debug"},
            {"id": "gpt-6.2-sol", "display": "GPT-6.2 Sol", "source": "codex-debug"},
            {"id": "GPT-6.2-SOL", "display": "Duplicate Upper", "source": "codex-debug"},
            {"id": "gpt-6.2-astra", "display": "GPT-6.2 Astra", "source": "codex-debug"},
        ]

    monkeypatch.setattr(agent_broker_mcp, "discover_codex_models", fake_discover)
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: True)

    # Before main() runs discovery, build_state never blocks or calls discovery.
    pre_options = dashboard_server.build_state(tmp_path)["options"]
    assert calls == 0
    for lane in ("labour", "review", "evaluator", "verdict"):
        assert pre_options["models"][lane]["codex"] == ["astra", "sol", "luna"]

    mid_state_holder: list[dict] = []

    class _FakeServer:
        server_address = ("127.0.0.1", 54321)
        last_api_activity = None

        def serve_forever(self) -> None:
            assert started.wait(timeout=2.0)
            mid_state_holder.append(dashboard_server.build_state(tmp_path))

        def server_close(self) -> None:
            return

    try:
        with (
            mock.patch("dashboard_server.make_server", return_value=_FakeServer()),
            mock.patch("dashboard_server.webbrowser.open"),
        ):
            assert dashboard_server.main(["--no-browser"], home=tmp_path) == 0
    finally:
        release.set()

    thread = dashboard_server._CODEX_DISCOVERY_THREAD
    assert thread is not None
    thread.join(timeout=2.0)

    # While discovery was still blocked, build_state returned only family words.
    assert len(mid_state_holder) == 1
    for lane in ("labour", "review", "evaluator", "verdict"):
        assert mid_state_holder[0]["options"]["models"][lane]["codex"] == [
            "astra",
            "sol",
            "luna",
        ]

    # After discovery finished, live models appear in all four lanes with display labels.
    post_options = dashboard_server.build_state(tmp_path)["options"]
    expected_codex = ["astra", "sol"]
    for lane in ("labour", "review", "evaluator", "verdict"):
        assert post_options["models"][lane]["codex"] == expected_codex
    assert post_options["labels"]["codex:luna"] == "Codex Luna (newest)"
    assert post_options["labels"]["codex:sol"] == "Codex Sol (newest)"
    assert post_options["labels"]["codex:astra"] == "Codex Astra (newest, decision tier)"
    assert post_options["labels"]["codex:gpt-6.2-sol"] == "GPT-6.2 Sol"
    assert post_options["labels"]["codex:gpt-6.2-astra"] == "GPT-6.2 Astra"

    # A second main() in the same process does not re-run discovery.
    with (
        mock.patch("dashboard_server.make_server", return_value=_FakeServer()),
        mock.patch("dashboard_server.webbrowser.open"),
    ):
        assert dashboard_server.main(["--no-browser"], home=tmp_path) == 0
    assert calls == 1

    # Discovery errors never raise in worker or build_state.
    dashboard_server._reset_codex_discovery_for_tests()
    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_codex_models",
        mock.Mock(side_effect=RuntimeError("codex unavailable")),
    )

    class _PlainFakeServer:
        server_address = ("127.0.0.1", 54322)
        last_api_activity = None

        def serve_forever(self) -> None:
            return

        def server_close(self) -> None:
            return

    with (
        mock.patch("dashboard_server.make_server", return_value=_PlainFakeServer()),
        mock.patch("dashboard_server.webbrowser.open"),
    ):
        assert dashboard_server.main(["--no-browser"], home=tmp_path) == 0
    err_thread = dashboard_server._CODEX_DISCOVERY_THREAD
    assert err_thread is not None
    err_thread.join(timeout=2.0)
    err_options = dashboard_server.build_state(tmp_path)["options"]
    for lane in ("labour", "review", "evaluator", "verdict"):
        assert err_options["models"][lane]["codex"] == ["astra", "sol", "luna"]


def test_page_js_renders_per_host_native_options_and_saved_fallback(
    tmp_path: Path,
) -> None:
    options = dashboard_server.build_state(tmp_path)["options"]
    assert options["native_models"] == {
        "labour": {
            "claude": ["reader", "workhorse", "opus", "fable"],
            "codex": ["reader", "workhorse"],
            "gemini": [],
        },
        "review": {
            "claude": ["reader", "workhorse", "opus", "fable"],
            "codex": ["reader", "workhorse"],
            "gemini": [],
        },
    }
    assert options["native_labels"] == {
        "claude": {
            "native:reader": "Claude Haiku (this host, native)",
            "native:workhorse": "Claude Sonnet (this host, native)",
            "native:opus": "Claude Opus (this host, native)",
            "native:fable": "Claude Fable (this host, native)",
        },
        "codex": {
            "native:reader": "Codex Luna (this host, native)",
            "native:workhorse": "Codex Sol (this host, native)",
        },
        "gemini": {},
    }

    html = dashboard_server._render_page("test-nonce-value")
    assert 'native: "This host (native subagent)"' in html
    assert "appState.options.native_models" in html
    assert "appState.options.native_labels" in html
    assert "labelFor(v, host)" in html
    assert 'current + " (saved)"' in html
    assert "o.selected = true;" in html
    assert "values.concat([current])" in html


def test_own_vendor_options_state_and_page_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_codex_models",
        lambda: [
            {"id": "gpt-6.2-sol", "display": "GPT-6.2 Sol", "source": "codex-debug"},
            {"id": "gpt-6.2-astra", "display": "GPT-6.2 Astra", "source": "codex-debug"},
        ],
    )
    dashboard_server._discover_codex_models_worker()
    options = dashboard_server.build_state(tmp_path)["options"]

    for lane in ("labour", "review"):
        assert options["models"][lane]["codex"] == ["astra", "sol"]
        assert options["native_models"][lane]["codex"] == ["reader", "workhorse"]
        assert options["native_models"][lane]["claude"] == [
            "reader",
            "workhorse",
            "opus",
            "fable",
        ]
    assert options["native_labels"]["codex"] == {
        "native:reader": "Codex Luna (this host, native)",
        "native:workhorse": "Codex Sol (this host, native)",
    }
    assert "codex:astra" in options["efforts_by_model"]
    assert "codex:gpt-6.2-sol" in options["efforts_by_model"]
    assert "codex:gpt-6.2-astra" in options["efforts_by_model"]

    html = dashboard_server._render_page("test-nonce-value")
    assert 'codex: "Codex CLI"' in html
    assert 'claude: "Claude CLI"' in html
    assert 'native: "This host (native subagent)"' in html
    assert 'if (host === "codex")' in html
    assert 'm !== "luna" && m !== "sol"' in html
    assert 'out.push("codex:" + m)' in html
    assert "if (agent === host)" in html


def test_efforts_by_model_and_defaults_for_all_vendors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "antigravity-models.json").write_text(
        json.dumps(
            {
                "slugs": [
                    "gemini-4-hydrogen-high",
                    "gemini-4-hydrogen-xhigh",
                    "gemini-4-hydrogen-medium",
                    "gemini-4-hydrogen-low",
                    "gemini-3.8-flash-high",
                    "gemini-3.8-flash-medium",
                    "gemini-3.8-flash-low",
                    "claude-sonnet-4-6",
                    "claude-opus-4-6-thinking",
                    "gpt-oss-120b-medium",
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_codex_models",
        lambda: [
            {
                "id": "gpt-6-sol",
                "display": "GPT-6 Sol",
                "source": "codex-debug",
                "default_reasoning_level": "low",
                "supported_reasoning_levels": [{"effort": "high"}, {"effort": "low"}],
            },
            {
                "id": "gpt-6.10-sol",
                "display": "GPT-6.10 Sol",
                "source": "codex-debug",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "xhigh"},
                    {"effort": "low"},
                    {"effort": "medium"},
                    {"effort": "high"},
                ],
            },
            {
                "id": "gpt-7-sol",
                "display": "Hidden Sol",
                "source": "codex-debug",
                "visibility": "hidden",
                "supported_reasoning_levels": [{"effort": "max"}],
            },
            {
                "id": "gpt-6.2-astra",
                "display": "GPT-6.2 Astra",
                "source": "codex-debug",
                "default_reasoning_level": "high",
                "supported_reasoning_levels": [
                    {"effort": "max"},
                    {"effort": "low"},
                    {"effort": "medium"},
                    {"effort": "high"},
                    {"effort": "xhigh"},
                ],
            },
            {
                "id": "gpt-5.5",
                "display": "GPT-5.5",
                "source": "codex-debug",
            },
        ],
    )
    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_claude_models",
        lambda: [
            {"id": "haiku", "display": "Claude Haiku", "supported_reasoning_levels": []},
            {
                "id": "sonnet",
                "display": "Claude Sonnet",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "high"},
                    {"effort": "low"},
                    {"effort": "medium"},
                ],
            },
            {"id": "opus", "display": "Claude Opus"},
            {"id": "fable", "display": "Claude Fable"},
        ],
    )

    dashboard_server._discover_codex_models_worker()
    options = dashboard_server.build_state(tmp_path)["options"]
    ebm = options["efforts_by_model"]
    dbm = options["default_effort_by_model"]

    assert ebm["antigravity:hydrogen"] == ["low", "medium", "high", "xhigh"]
    assert ebm["antigravity:flash"] == ["low", "medium", "high"]
    assert ebm["antigravity:gpt-oss-120b"] == ["medium"]
    assert ebm["antigravity:claude-sonnet-4-6"] == []
    assert ebm["antigravity:claude-opus-4-6-thinking"] == []
    assert ebm["antigravity:neon"] == ["high", "xhigh"]
    assert ebm["antigravity:carbon"] == ["high", "xhigh"]

    assert ebm["codex:gpt-6-sol"] == ["low", "high"]
    assert ebm["codex:gpt-6.10-sol"] == ["low", "medium", "high", "xhigh"]
    assert ebm["codex:sol"] == ["low", "medium", "high", "xhigh"]
    assert ebm["codex:gpt-6.2-astra"] == ["low", "medium", "high", "xhigh", "max"]
    assert ebm["codex:astra"] == ["low", "medium", "high", "xhigh", "max"]
    assert ebm["codex:luna"] == ["low", "medium", "high", "xhigh"]
    assert ebm["codex:gpt-5.5"] == ["low", "medium", "high", "xhigh"]

    assert ebm["claude:haiku"] == []
    assert ebm["claude:sonnet"] == ["low", "medium", "high"]
    assert ebm["claude:opus"] == ["low", "medium", "high", "xhigh", "max"]
    assert ebm["claude:fable"] == ["low", "medium", "high", "xhigh", "max"]

    assert ebm["native:reader"] == []
    assert ebm["native:workhorse"] == []
    assert ebm["native:opus"] == []
    assert ebm["native:fable"] == []

    # Every offered agent:model value across all lanes has an entry in efforts_by_model.
    for lane in ("labour", "review", "evaluator", "verdict"):
        for agent, model_list in options["models"][lane].items():
            if agent in ("agents", "native"):
                continue
            for m in model_list:
                assert f"{agent}:{m}" in ebm
    for lane in ("labour", "review"):
        for host_list in options["native_models"][lane].values():
            for m in host_list:
                assert f"native:{m}" in ebm

    assert dbm["codex:gpt-6-sol"] == "low"
    assert dbm["codex:gpt-6.10-sol"] == "medium"
    assert dbm["codex:sol"] == "medium"
    assert dbm["codex:gpt-6.2-astra"] == "high"
    assert dbm["codex:astra"] == "high"
    assert dbm["claude:sonnet"] == "medium"
    assert dbm["antigravity:neon"] == "xhigh"
    assert "codex:gpt-5.5" not in dbm
    assert "codex:luna" not in dbm
    assert "claude:haiku" not in dbm

    # Absent catalog & no claude metadata: neon/carbon keep ['high', 'xhigh'], claude falls back to 5 tiers.
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setattr(
        agent_broker_mcp,
        "discover_claude_models",
        lambda: [{"id": m, "display": m} for m in ("haiku", "sonnet", "opus", "fable")],
    )
    fallback_opts = dashboard_server.build_state(empty_home)["options"]
    assert fallback_opts["efforts_by_model"]["antigravity:neon"] == ["high", "xhigh"]
    assert fallback_opts["efforts_by_model"]["antigravity:carbon"] == ["high", "xhigh"]
    assert fallback_opts["efforts_by_model"]["antigravity:hydrogen"] == [
        "low",
        "medium",
        "high",
        "xhigh",
    ]
    for cm in ("haiku", "sonnet", "opus", "fable"):
        assert fallback_opts["efforts_by_model"][f"claude:{cm}"] == [
            "low",
            "medium",
            "high",
            "xhigh",
            "max",
        ]


def test_page_js_efforts_by_model_hidden_null_and_default_fallback() -> None:
    html = dashboard_server._render_page("test-nonce-value")
    assert "appState.options.efforts_by_model" in html
    assert "Object.prototype.hasOwnProperty.call(byModel, value)" in html
    assert "Array.isArray(byModel[value])" in html
    assert 'if (lane === "evaluator" && agent === "antigravity") return ["high", "xhigh"];' in html
    assert "(appState.options.efforts || {})[agent] || []" in html
    assert "if (efforts && efforts.length > 0)" in html
    assert "slot.effort = null;" in html
    assert "for (const eff of efforts)" in html
    assert "if (slot.effort && !effList.includes(slot.effort))" not in html
    assert "appState.options.default_effort_by_model" in html
    assert 'if (modelDefault && efforts.includes(modelDefault)) return modelDefault;' in html
    assert 'if (efforts.includes("high")) return "high";' in html
    assert "return efforts[0];" in html


def test_page_script_is_valid_javascript(tmp_path):
    """_PAGE_HTML is a normal Python string: a JS "\\n" written as "\n" becomes a raw
    newline inside a JS string literal and the whole page stops loading (1.0.89)."""
    import re
    import shutil
    import subprocess

    import dashboard_server as page_module

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", page_module._PAGE_HTML, re.S)
    assert scripts
    js = tmp_path / "page.js"
    js.write_text("\n;\n".join(scripts), encoding="utf-8")
    proc = subprocess.run(
        [node, "--check", str(js)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]

def test_page_js_native_slot_model_effort_and_fable_ask(tmp_path: Path) -> None:
    options = dashboard_server.build_state(tmp_path)["options"]
    labels = options["native_labels"]
    assert labels["claude"]["native:reader"] == "Claude Haiku (this host, native)"
    assert labels["claude"]["native:workhorse"] == "Claude Sonnet (this host, native)"
    assert labels["claude"]["native:opus"] == "Claude Opus (this host, native)"
    assert labels["claude"]["native:fable"] == "Claude Fable (this host, native)"
    assert labels["codex"]["native:workhorse"] == "Codex Sol (this host, native)"
    assert labels["codex"]["native:reader"] == "Codex Luna (this host, native)"

    html = dashboard_server._render_page("test-nonce-value")
    assert 'slot.model = model;\n        slot.role = "workhorse";' in html
    assert '"native:" + (slot.model || slot.role || "workhorse")' in html
    assert 'roleDefault.textContent = "Role default";' in html
    assert 'nativeEfforts(cfg.host, value)' in html
    assert '["minimal", "low", "medium", "high", "xhigh", "max"]' in html
    ask = html.index('<option value="ask">Ask me each time</option>')
    assert ask < html.index('<option value="on_request">')


def test_entry_dashboard_hidden_launcher(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[list[str], dict]] = []
    fake_proc = mock.MagicMock()

    def fake_popen(argv: list[str], **kwargs) -> mock.MagicMock:
        calls.append((list(argv), dict(kwargs)))
        return fake_proc

    monkeypatch.setattr(agent_broker_entry, "_popen", fake_popen)

    # Child guard exits 2 with today's message and never calls the Popen hook.
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    monkeypatch.setattr(agent_broker_entry.os, "name", "nt")
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "dashboard", "--hidden"])
    assert agent_broker_entry.run() == 2
    assert "dashboard needs an interactive terminal; run it yourself" in capsys.readouterr().err
    assert calls == []
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)

    # Windows frozen binary spawns itself with 'dashboard', other args kept, '--hidden' dropped.
    monkeypatch.setattr(agent_broker_entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(agent_broker_entry.sys, "executable", r"C:\tools\agent-switchboard.exe")
    monkeypatch.setenv("SWITCHBOARD_TEST_MARKER", "keep-me")
    monkeypatch.setattr(
        sys,
        "argv",
        ["agent-switchboard", "dashboard", "--port", "9123", "--hidden", "--no-browser"],
    )
    assert agent_broker_entry.run() == 0
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv == [
        r"C:\tools\agent-switchboard.exe",
        "dashboard",
        "--port",
        "9123",
        "--no-browser",
    ]
    expected_flags = (
        getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    )
    assert kwargs["creationflags"] == expected_flags
    startupinfo = kwargs["startupinfo"]
    assert startupinfo.dwFlags & getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001)
    assert startupinfo.wShowWindow == 0
    assert "stdin" not in kwargs
    assert "stdout" not in kwargs
    assert "stderr" not in kwargs
    assert kwargs["env"]["AGENT_BROKER_DASHBOARD_HIDDEN"] == "1"
    assert kwargs["env"]["SWITCHBOARD_TEST_MARKER"] == "keep-me"
    fake_proc.wait.assert_not_called()
    fake_proc.communicate.assert_not_called()

    # Windows non-frozen spawns sys.executable + entry script.
    calls.clear()
    monkeypatch.setattr(agent_broker_entry.sys, "frozen", False, raising=False)
    monkeypatch.setattr(agent_broker_entry.sys, "executable", r"C:\Python310\python.exe")
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "dashboard", "--hidden"])
    assert agent_broker_entry.run() == 0
    assert len(calls) == 1
    assert calls[0][0] == [
        r"C:\Python310\python.exe",
        str(Path(agent_broker_entry.__file__).resolve()),
        "dashboard",
    ]

    # Non-Windows '--hidden' runs plain dashboard directly without calling the hook.
    calls.clear()
    monkeypatch.setattr(agent_broker_entry.os, "name", "posix")
    monkeypatch.setattr(
        sys, "argv", ["agent-switchboard", "dashboard", "--hidden", "--no-browser"]
    )
    with mock.patch("dashboard_server.main", return_value=0) as dash_main:
        assert agent_broker_entry.run() == 0
    dash_main.assert_called_once_with(["--no-browser"])
    assert calls == []


def test_main_hides_console_only_when_hidden_env_and_guards_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes

    show_calls: list[tuple[int, int]] = []

    class _Kernel32:
        @staticmethod
        def GetConsoleWindow() -> int:
            return 456

    class _User32:
        @staticmethod
        def ShowWindow(hwnd: int, cmd: int) -> int:
            show_calls.append((hwnd, cmd))
            return 1

    fake_server = mock.MagicMock()
    fake_server.server_address = ("127.0.0.1", 54321)
    fake_server.last_api_activity = None
    fake_server.serve_forever.side_effect = KeyboardInterrupt

    monkeypatch.setattr(dashboard_server.os, "name", "nt")
    monkeypatch.setattr(ctypes, "windll", mock.Mock(kernel32=_Kernel32(), user32=_User32()), raising=False)

    # Guard failure never hides console even if AGENT_BROKER_DASHBOARD_HIDDEN=1.
    monkeypatch.setenv("AGENT_BROKER_DASHBOARD_HIDDEN", "1")
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: False)
    assert dashboard_server.main(["--no-browser"], home=tmp_path) == 2
    assert show_calls == []

    # Guards pass without AGENT_BROKER_DASHBOARD_HIDDEN -> does not hide console.
    monkeypatch.delenv("AGENT_BROKER_DASHBOARD_HIDDEN", raising=False)
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: True)
    with mock.patch("dashboard_server.make_server", return_value=fake_server):
        assert dashboard_server.main(["--no-browser"], home=tmp_path) == 0
    assert show_calls == []

    # Guards pass with AGENT_BROKER_DASHBOARD_HIDDEN=1 -> hides own console window.
    monkeypatch.setenv("AGENT_BROKER_DASHBOARD_HIDDEN", "1")
    with mock.patch("dashboard_server.make_server", return_value=fake_server):
        assert dashboard_server.main(["--no-browser"], home=tmp_path) == 0
    assert show_calls == [(456, 0)]

    # Best-effort: ShowWindow/windll failure never raises.
    monkeypatch.setattr(ctypes, "windll", mock.Mock(side_effect=RuntimeError("boom")), raising=False)
    with mock.patch("dashboard_server.make_server", return_value=fake_server):
        assert dashboard_server.main(["--no-browser"], home=tmp_path) == 0


def test_should_exit_heartbeat_rules() -> None:
    started = 1000.0
    # Fresh start
    assert dashboard_server._should_exit(1000.0, started, None) is False
    # Never beat < 600 s
    assert dashboard_server._should_exit(1599.9, started, None) is False
    # Never beat > 600 s
    assert dashboard_server._should_exit(1600.1, started, None) is True
    # Beat recent (< 180 s)
    assert dashboard_server._should_exit(1700.0, started, 1650.0) is False
    assert dashboard_server._should_exit(1829.9, started, 1650.0) is False
    # Beat stale (> 180 s), including last_beat=0.0
    assert dashboard_server._should_exit(1830.1, started, 1650.0) is True
    assert dashboard_server._should_exit(181.0, 0.0, 0.0) is True


def test_heartbeat_endpoint_auth_recording_and_page_js(running_server) -> None:
    server, _home, port = running_server
    assert server.last_heartbeat is None

    # Unauthenticated / invalid requests are rejected just like other endpoints.
    assert _request(
        port,
        "POST",
        "/api/heartbeat",
        headers={"Host": f"127.0.0.1:{port}", "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
        body="{}",
    )[0] == 401
    assert _request(
        port,
        "POST",
        "/api/heartbeat",
        headers={
            "Host": f"127.0.0.1:{port}",
            "X-Switchboard-Token": "wrong-token",
            "Origin": f"http://127.0.0.1:{port}",
            "Content-Type": "application/json",
        },
        body="{}",
    )[0] == 401
    assert _request(
        port,
        "POST",
        "/api/heartbeat",
        headers=_auth_headers(port, content_type="application/json"),
        body="{}",
    )[0] == 403
    assert _request(
        port,
        "POST",
        "/api/heartbeat",
        headers=_auth_headers(port, origin="http://evil.example", content_type="application/json"),
        body="{}",
    )[0] == 403
    assert _request(
        port,
        "POST",
        "/api/heartbeat",
        headers=_auth_headers(port, origin=f"http://127.0.0.1:{port}", content_type="text/plain"),
        body="{}",
    )[0] == 415
    assert _request(port, "GET", "/api/heartbeat", headers=_auth_headers(port))[0] == 405
    assert server.last_heartbeat is None

    # Authenticated POST records heartbeat and returns 200.
    status, data = _post(port, "/api/heartbeat", {})
    assert status == 200
    assert data == {"ok": True}
    assert isinstance(server.last_heartbeat, float)

    html = dashboard_server._render_page("test-nonce-value")
    assert 'apiFetch("/api/heartbeat"' in html
    assert "sendHeartbeat();" in html
    assert "window.setInterval(sendHeartbeat, 30000);" in html


def test_watchdog_only_starts_from_main_and_exits_on_stale_heartbeat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if getattr(sys, "_gfy_guard", False):
        pytest.skip("gfy_adapter network guard active in this process")

    # Constructing the server directly never starts a watchdog thread.
    with mock.patch("dashboard_server.threading.Thread") as thread_cls:
        srv = dashboard_server.make_server(tmp_path, FIXED_TOKEN, 0)
    try:
        thread_cls.assert_not_called()
    finally:
        srv.server_close()

    # In main(), stale startup (no heartbeat) stops the server even when IDLE_TIMEOUT_SECONDS is large.
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: True)
    monkeypatch.setattr(dashboard_server, "IDLE_TIMEOUT_SECONDS", 3600)
    monkeypatch.setattr(dashboard_server, "STARTUP_HEARTBEAT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(dashboard_server, "HEARTBEAT_TIMEOUT_SECONDS", 0.05)
    assert dashboard_server.main(["--no-browser"], home=tmp_path) == 0

    # Watchdog stops the server when a heartbeat was seen and becomes stale > HEARTBEAT_TIMEOUT_SECONDS.
    monkeypatch.setattr(dashboard_server, "STARTUP_HEARTBEAT_TIMEOUT_SECONDS", 3600)
    monkeypatch.setattr(dashboard_server, "HEARTBEAT_TIMEOUT_SECONDS", 0.05)
    srv = dashboard_server.make_server(tmp_path, FIXED_TOKEN, 0)
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()
    stop_event = threading.Event()
    try:
        srv.record_heartbeat()
        wd = threading.Thread(
            target=dashboard_server._idle_watchdog,
            args=(srv, stop_event, 3600),
            daemon=True,
        )
        wd.start()
        wd.join(timeout=2.0)
        assert not wd.is_alive()
    finally:
        stop_event.set()
        srv.shutdown()
        srv_thread.join(timeout=2.0)
        srv.server_close()


def test_bridge_open_dashboard_spawns_hidden_directly_and_version_bumped() -> None:
    import shutil

    pkg_path = (
        Path(__file__).resolve().parent.parent
        / "extensions"
        / "antigravity-agent-broker-bridge"
        / "package.json"
    )
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    assert pkg["version"] == "1.0.60"

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    panel_path = pkg_path.with_name("switchboard_panel.js")
    script = """
const Module = require('module');
const os = require('os');
const cp = require('child_process');
const panelPath = process.argv[1];
const spawns = [];
const messages = [];
const cmds = [];
const vscodeMock = {
  EventEmitter: class {
    constructor() { this.event = () => ({ dispose() {} }); }
    fire() {}
  },
  workspace: {
    getConfiguration: () => ({
      get: (k, d) => (k === 'brokerPath' ? process.argv[2] : (k === 'pythonPath' ? 'py-test' : d)),
    }),
    onDidChangeConfiguration: () => ({ dispose() {} }),
  },
  window: {
    showErrorMessage: msg => messages.push(['err', msg]),
    setStatusBarMessage: msg => messages.push(['status', msg]),
    createTreeView: () => ({ dispose() {} }),
    createStatusBarItem: () => ({ show() {}, dispose() {} }),
  },
  commands: { registerCommand: (id, fn) => { cmds.push([id, fn]); return { dispose() {} }; } },
  StatusBarAlignment: { Left: 1 },
};
const origLoad = Module._load;
Module._load = function(request, parent, isMain) {
  if (request === 'vscode') return vscodeMock;
  return origLoad.apply(this, arguments);
};
const origSpawn = cp.spawn;
cp.spawn = function(cmd, args, opts) {
  const child = {
    unrefCalled: false,
    on() {},
    unref() { this.unrefCalled = true; },
  };
  spawns.push({ cmd, args, opts, child });
  return child;
};
const panel = require(panelPath);
panel.activate({ subscriptions: [] });
const openCmd = cmds.find(([id]) => id === 'switchboard.openDashboard')[1];
openCmd();
cp.spawn = origSpawn;
process.stdout.write(JSON.stringify({ spawns: spawns.map(s => ({ cmd: s.cmd, args: s.args, opts: s.opts, unref: s.child.unrefCalled })), home: os.homedir(), messages }));
"""
    for target in (sys.executable, str(Path(agent_broker_entry.__file__).resolve())):
        proc = subprocess.run(
            [node, "-e", script, str(panel_path), target],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert len(data["spawns"]) == 1
        call = data["spawns"][0]
        if target.lower().endswith(".exe"):
            assert call["cmd"] == target
            assert call["args"] == ["dashboard", "--hidden"]
        else:
            assert call["cmd"] == "py-test"
            assert call["args"] == [target, "dashboard", "--hidden"]
        assert call["opts"] == {
            "detached": True,
            "stdio": "ignore",
            "windowsHide": True,
            "cwd": data["home"],
        }
        assert call["unref"] is True
        assert not call["cmd"].lower().endswith("cmd.exe")
        assert "start" not in call["args"]
        assert ["status", "$(sync~spin) Opening Switchboard settings..."] in data["messages"]


def test_launch_log_records_launcher_guards_lifecycle_and_redacts_token_and_trims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    log_path = home / dashboard_server.LAUNCH_LOG_FILE
    monkeypatch.setenv("AGENT_BROKER_HOME", str(home))

    # Launcher guard refusal before returning 2.
    fake_proc = mock.MagicMock()
    fake_proc.pid = 4321
    monkeypatch.setattr(agent_broker_entry, "_popen", mock.Mock(return_value=fake_proc))
    monkeypatch.setattr(agent_broker_entry.os, "name", "nt")
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "dashboard", "--hidden"])
    assert agent_broker_entry.run() == 2
    capsys.readouterr()

    # Launcher start + child spawned (pid).
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)
    monkeypatch.setattr(agent_broker_entry.sys, "frozen", True, raising=False)
    monkeypatch.setattr(agent_broker_entry.sys, "executable", r"C:\tools\agent-switchboard.exe")
    monkeypatch.setattr(sys, "argv", ["agent-switchboard", "dashboard", "--hidden"])
    assert agent_broker_entry.run() == 0

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4
    assert "launcher start" in lines[0]
    assert "guard refused: AGENT_BROKER_CHILD=1" in lines[1]
    assert "launcher start" in lines[2]
    assert "child spawned (pid=4321)" in lines[3]

    # Server guard refusals before returning 2.
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    assert dashboard_server.main(["--no-browser"], home=home) == 2
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: False)
    assert dashboard_server.main(["--no-browser"], home=home) == 2
    capsys.readouterr()

    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert "guard refused: AGENT_BROKER_CHILD=1" in lines[-2]
    assert "guard refused: stdin_is_console=False" in lines[-1]

    # Server listening, browser open ok/error (never leaks token or URL), and exit reasons.
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: True)
    seen_tokens: list[str] = []

    def make_fake_server(_home, token: str, _port: int):
        seen_tokens.append(token)
        srv = mock.MagicMock()
        srv.server_address = ("127.0.0.1", 54321)
        srv.last_api_activity = None
        srv.serve_forever.side_effect = KeyboardInterrupt
        return srv

    with (
        mock.patch("dashboard_server.make_server", side_effect=make_fake_server),
        mock.patch("dashboard_server.webbrowser.open", return_value=True),
    ):
        assert dashboard_server.main([], home=home) == 0
    capsys.readouterr()

    def failing_browser(url: str) -> bool:
        raise RuntimeError(f"cannot open {url}")

    with (
        mock.patch("dashboard_server.make_server", side_effect=make_fake_server),
        mock.patch("dashboard_server.webbrowser.open", side_effect=failing_browser),
    ):
        assert dashboard_server.main([], home=home) == 0
    capsys.readouterr()

    with (
        mock.patch("dashboard_server.make_server", side_effect=make_fake_server),
        mock.patch("dashboard_server.webbrowser.open", return_value=False),
    ):
        assert dashboard_server.main([], home=home) == 0
    capsys.readouterr()

    # Watchdog idle and heartbeat timeout exit reasons (no real sockets).
    class _WatchdogFakeServer:
        def __init__(self, _home, token: str, _port: int) -> None:
            seen_tokens.append(token)
            self.server_address = ("127.0.0.1", 54322)
            now = dashboard_server.time.monotonic()
            self.started_at = now
            self.last_api_activity = now
            self.last_heartbeat = None
            self._stopped = dashboard_server.threading.Event()

        def serve_forever(self) -> None:
            assert self._stopped.wait(timeout=3.0)

        def shutdown(self) -> None:
            self._stopped.set()

        def server_close(self) -> None:
            return

    monkeypatch.setattr(dashboard_server, "IDLE_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(dashboard_server, "STARTUP_HEARTBEAT_TIMEOUT_SECONDS", 3600)
    with mock.patch("dashboard_server.make_server", side_effect=_WatchdogFakeServer):
        assert dashboard_server.main(["--no-browser"], home=home) == 0
    capsys.readouterr()

    monkeypatch.setattr(dashboard_server, "IDLE_TIMEOUT_SECONDS", 3600)
    monkeypatch.setattr(dashboard_server, "STARTUP_HEARTBEAT_TIMEOUT_SECONDS", 0.02)
    with mock.patch("dashboard_server.make_server", side_effect=_WatchdogFakeServer):
        assert dashboard_server.main(["--no-browser"], home=home) == 0
    capsys.readouterr()

    log_text = log_path.read_text(encoding="utf-8")
    assert "server listening (port=54321)" in log_text
    assert "browser open ok" in log_text
    assert "browser open error: RuntimeError" in log_text
    assert "browser open error: webbrowser.open returned False" in log_text
    assert "exit (interrupt)" in log_text
    assert "exit (idle)" in log_text
    assert "exit (heartbeat timeout)" in log_text
    assert "#t=" not in log_text
    assert "http://" not in log_text
    assert len(seen_tokens) == 5
    for tok in seen_tokens:
        assert tok not in log_text

    # Log file keeps at most the last 200 lines.
    log_path.write_text(
        "\n".join(f"2026-01-01T00:00:00+00:00 [pid=1] old-{i}" for i in range(250)) + "\n",
        encoding="utf-8",
    )
    dashboard_server._append_launch_log(home, "trimmed-latest-entry")
    kept_lines = log_path.read_text(encoding="utf-8").splitlines()
    assert len(kept_lines) == 200
    assert "old-50" not in kept_lines[0]
    assert "old-51" in kept_lines[0]
    assert "trimmed-latest-entry" in kept_lines[-1]

    # Logging never raises even if disk write fails.
    with mock.patch("dashboard_server.atomic_write_text", side_effect=PermissionError("denied")):
        dashboard_server._append_launch_log(home, "must-not-raise")
        with mock.patch("dashboard_server.make_server", side_effect=make_fake_server):
            assert dashboard_server.main(["--no-browser"], home=home) == 0
    capsys.readouterr()


def test_ready_marker_written_atomically_and_removed_only_for_own_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / "home"
    ready_path = home / dashboard_server.READY_MARKER_FILE
    monkeypatch.setattr("owner_rules.stdin_is_console", lambda: True)

    observed_during_serve: dict[str, object] = {}

    class _InspectServer:
        server_address = ("127.0.0.1", 55123)
        last_api_activity = None

        def serve_forever(self) -> None:
            raw = ready_path.read_text(encoding="utf-8")
            observed_during_serve["raw"] = raw
            observed_during_serve["data"] = json.loads(raw)

        def server_close(self) -> None:
            return

    real_atomic_write = dashboard_server.atomic_write_text
    atomic_targets: list[Path] = []

    def spy_atomic_write(path: Path, content: str, encoding: str = "utf-8") -> None:
        atomic_targets.append(Path(path))
        real_atomic_write(path, content, encoding=encoding)

    monkeypatch.setattr(dashboard_server, "atomic_write_text", spy_atomic_write)
    with (
        mock.patch("dashboard_server.make_server", return_value=_InspectServer()),
        mock.patch("dashboard_server.webbrowser.open", return_value=True),
    ):
        assert dashboard_server.main([], home=home) == 0
    capsys.readouterr()

    assert ready_path in atomic_targets
    data = observed_during_serve["data"]
    assert isinstance(data, dict)
    assert set(data.keys()) == {"pid", "port", "started_at"}
    assert data["pid"] == os.getpid()
    assert data["port"] == 55123
    assert isinstance(data["started_at"], float)
    assert "#t=" not in str(observed_during_serve["raw"])
    assert "token" not in str(observed_during_serve["raw"]).lower()
    assert not ready_path.exists()

    # Overwritten by a newer process PID -> our exit must NOT remove it.
    class _OverwriteServer:
        server_address = ("127.0.0.1", 55124)
        last_api_activity = None

        def serve_forever(self) -> None:
            ready_path.write_text(
                json.dumps({"pid": os.getpid() + 99999, "port": 60000, "started_at": 1234.5}),
                encoding="utf-8",
            )

        def server_close(self) -> None:
            return

    with (
        mock.patch("dashboard_server.make_server", return_value=_OverwriteServer()),
        mock.patch("dashboard_server.webbrowser.open"),
    ):
        assert dashboard_server.main(["--no-browser"], home=home) == 0
    capsys.readouterr()
    assert ready_path.is_file()
    assert json.loads(ready_path.read_text(encoding="utf-8"))["pid"] == os.getpid() + 99999

    # Guard refusal never removes an existing ready marker.
    monkeypatch.setenv("AGENT_BROKER_CHILD", "1")
    assert dashboard_server.main(["--no-browser"], home=home) == 2
    capsys.readouterr()
    monkeypatch.delenv("AGENT_BROKER_CHILD", raising=False)
    assert ready_path.is_file()

    # Malformed marker or write failure never raises.
    ready_path.write_text("{not json", encoding="utf-8")
    dashboard_server._remove_ready_marker(home, own_pid=os.getpid())
    assert ready_path.is_file()
    with mock.patch("dashboard_server.atomic_write_text", side_effect=OSError("disk full")):
        dashboard_server._write_ready_marker(home, pid=os.getpid(), port=55125)


def test_bridge_open_dashboard_polling_double_click_and_timeout_retry(tmp_path: Path) -> None:
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")

    panel_path = (
        Path(__file__).resolve().parent.parent
        / "extensions"
        / "antigravity-agent-broker-bridge"
        / "switchboard_panel.js"
    )
    script = """
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const Module = require('module');
const os = require('os');
const cp = require('child_process');

const panelPath = process.argv[1];
const brokerExe = process.argv[2];
const envHome = process.argv[3];
const fallbackRoot = process.argv[4];

function runScenario(useEnvHome) {
  if (useEnvHome) {
    process.env.AGENT_BROKER_HOME = envHome;
  } else {
    delete process.env.AGENT_BROKER_HOME;
  }
  const expectedHome = useEnvHome ? envHome : path.join(fallbackRoot, '.agent-broker');
  fs.mkdirSync(expectedHome, { recursive: true });
  const readyFile = path.join(expectedHome, 'dashboard-ready.json');
  const logFile = path.join(expectedHome, 'dashboard-launch.log');

  const spawns = [];
  const infos = [];
  const warnings = [];
  const errors = [];
  const statuses = [];
  const cmds = [];
  let warningChoices = [];
  let nextTimerId = 1;
  const intervals = new Map();
  const timeouts = new Map();

  const origSetInterval = global.setInterval;
  const origClearInterval = global.clearInterval;
  const origSetTimeout = global.setTimeout;
  const origClearTimeout = global.clearTimeout;
  const origHomedir = os.homedir;
  const origSpawn = cp.spawn;
  const origLoad = Module._load;

  global.setInterval = (fn, ms) => {
    const id = nextTimerId++;
    intervals.set(id, { fn, ms, unreffed: false });
    return { id, unref() { const t = intervals.get(id); if (t) t.unreffed = true; } };
  };
  global.clearInterval = handle => { if (handle && handle.id) intervals.delete(handle.id); };
  global.setTimeout = (fn, ms) => {
    const id = nextTimerId++;
    timeouts.set(id, { fn, ms, unreffed: false });
    return { id, unref() { const t = timeouts.get(id); if (t) t.unreffed = true; } };
  };
  global.clearTimeout = handle => { if (handle && handle.id) timeouts.delete(handle.id); };
  os.homedir = () => fallbackRoot;

  const vscodeMock = {
    EventEmitter: class {
      constructor() { this.event = () => ({ dispose() {} }); }
      fire() {}
    },
    workspace: {
      getConfiguration: () => ({
        get: (k, d) => (k === 'brokerPath' ? brokerExe : (k === 'pythonPath' ? 'py-test' : d)),
      }),
      onDidChangeConfiguration: () => ({ dispose() {} }),
    },
    window: {
      showErrorMessage: msg => errors.push(msg),
      showInformationMessage: msg => infos.push(msg),
      showWarningMessage: (msg, ...buttons) => {
        warnings.push({ msg, buttons });
        return Promise.resolve(warningChoices.shift());
      },
      setStatusBarMessage: msg => {
        const entry = { msg, disposed: false };
        statuses.push(entry);
        return { dispose() { entry.disposed = true; } };
      },
      createTreeView: () => ({ dispose() {} }),
      createStatusBarItem: () => ({ show() {}, dispose() {} }),
    },
    commands: { registerCommand: (id, fn) => { cmds.push([id, fn]); return { dispose() {} }; } },
    StatusBarAlignment: { Left: 1 },
  };
  Module._load = function(request, parent, isMain) {
    if (request === 'vscode') return vscodeMock;
    return origLoad.apply(this, arguments);
  };
  cp.spawn = function(cmd, args, opts) {
    const child = { unrefCalled: false, on() {}, unref() { this.unrefCalled = true; } };
    spawns.push({ cmd, args, opts, child });
    return child;
  };

  delete require.cache[require.resolve(panelPath)];
  const panel = require(panelPath);
  panel.activate({ subscriptions: [] });
  const openCmd = cmds.find(([id]) => id === 'switchboard.openDashboard')[1];

  // 1. Stale marker from earlier session must be ignored; double-click shows info without spawning.
  const staleTs = (Date.now() / 1000) - 60;
  fs.writeFileSync(readyFile, JSON.stringify({ pid: 100, port: 5000, started_at: staleTs }), 'utf8');
  openCmd();
  assert.strictEqual(spawns.length, 1);
  assert.strictEqual(statuses.length, 1);
  assert.strictEqual(statuses[0].msg, '$(sync~spin) Opening Switchboard settings...');
  assert.strictEqual(statuses[0].disposed, false);
  const pollList = Array.from(intervals.values());
  const timeoutList = Array.from(timeouts.values());
  assert.strictEqual(pollList.length, 1);
  assert.strictEqual(pollList[0].ms, 500);
  assert.strictEqual(timeoutList.length, 1);
  assert.strictEqual(timeoutList[0].ms, 45000);

  openCmd();
  assert.strictEqual(spawns.length, 1);
  assert.deepStrictEqual(infos, ['Switchboard settings are opening...']);

  pollList[0].fn();
  assert.strictEqual(statuses[0].disposed, false);

  // 2. Fresh marker within clickTime - 2s clears status bar and timers.
  const freshTs = (Date.now() / 1000) - 0.5;
  fs.writeFileSync(readyFile, JSON.stringify({ pid: 200, port: 5001, started_at: freshTs }), 'utf8');
  pollList[0].fn();
  assert.strictEqual(statuses[0].disposed, true);
  assert.strictEqual(intervals.size, 0);
  assert.strictEqual(timeouts.size, 0);

  // 3. After 45s timeout without fresh marker: clears status, warns with log path, Try again restarts launch.
  fs.unlinkSync(readyFile);
  warningChoices = ['Try again', undefined];
  openCmd();
  assert.strictEqual(spawns.length, 2);
  assert.strictEqual(statuses.length, 2);
  assert.strictEqual(statuses[1].disposed, false);
  const activeTimeout = Array.from(timeouts.values())[0];
  activeTimeout.fn();
  assert.strictEqual(statuses[1].disposed, true);
  assert.strictEqual(warnings.length, 1);
  assert.strictEqual(warnings[0].msg, `Switchboard settings did not open. Log: ${logFile}`);
  assert.deepStrictEqual(warnings[0].buttons, ['Try again']);

  return new Promise(resolve => {
    origSetTimeout(() => {
      try {
        assert.strictEqual(spawns.length, 3);
        assert.strictEqual(statuses.length, 3);
        assert.strictEqual(errors.length, 0);
        panel.deactivate();
        assert.strictEqual(statuses[2].disposed, true);
      } finally {
        global.setInterval = origSetInterval;
        global.clearInterval = origClearInterval;
        global.setTimeout = origSetTimeout;
        global.clearTimeout = origClearTimeout;
        os.homedir = origHomedir;
        cp.spawn = origSpawn;
        Module._load = origLoad;
      }
      resolve();
    }, 0);
  });
}

Promise.resolve()
  .then(() => runScenario(true))
  .then(() => runScenario(false))
  .then(() => { process.stdout.write('OK'); })
  .catch(err => { console.error(err); process.exit(1); });
"""
    env_home = tmp_path / "env-broker-home"
    fallback_home = tmp_path / "fallback-user-home"
    proc = subprocess.run(
        [node, "-e", script, str(panel_path), sys.executable, str(env_home), str(fallback_home)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")
    assert proc.stdout == "OK"


def test_ask_all_page_source_and_api_round_trip(running_server) -> None:
    _server, _home, port = running_server
    status, _hdrs, body = _request(port, "GET", "/", headers={"Host": f"127.0.0.1:{port}"})
    assert status == 200
    html = body.decode("utf-8")

    for snippet in (
        "Split the work",
        "Ask all",
        "Every model here reviews each piece of work.",
        "Every evaluator here answers each decision; the final verdict reads them all.",
        "slot-slider-wrap hidden",
        "total-pill hidden",
        "slots.length >= 3",
        "review_mix.modes",
        "evaluator_mode",
        'if (item.mode === "all") continue;',
        "mode-switch",
        "mode-hint",
    ):
        assert snippet in html, snippet

    cfg = copy.deepcopy(owner_settings.default_settings())
    cfg["review_mix"]["modes"] = {"claude": "all"}
    cfg["review_mix"]["hosts"]["claude"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 40},
        {"id": "hydro", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 40},
    ]
    cfg["decision"]["bounded"]["evaluator_mode"] = "all"
    cfg["decision"]["bounded"]["evaluators"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 30},
        {"id": "carbon", "agent": "antigravity", "model": "carbon", "effort": "high", "percent": 30},
    ]
    status, data = _post(port, "/api/settings", {"expected_revision": 0, "settings": cfg})
    assert status == 200, data
    saved = data["state"]["settings"]
    assert saved["review_mix"]["modes"] == {"claude": "all"}
    assert [s["percent"] for s in saved["review_mix"]["hosts"]["claude"]] == [40, 40]
    assert saved["decision"]["bounded"]["evaluator_mode"] == "all"
    assert [s["percent"] for s in saved["decision"]["bounded"]["evaluators"]] == [30, 30]

    # Switching back to split with sum != 100 is rejected.
    bad_split = copy.deepcopy(saved)
    bad_split["review_mix"]["modes"]["claude"] = "split"
    status, data = _post(port, "/api/settings", {"expected_revision": 1, "settings": bad_split})
    assert status == 400
    assert any("must be 100" in err for err in data["errors"])

    # Duplicate model and >3 slots are rejected in 'all' mode.
    bad_dup = copy.deepcopy(saved)
    bad_dup["review_mix"]["hosts"]["claude"][1] = {
        "id": "neon-2", "agent": "antigravity", "model": "neon", "effort": "high", "percent": 40
    }
    status, data = _post(port, "/api/settings", {"expected_revision": 1, "settings": bad_dup})
    assert status == 400
    assert any("Ask all lists each model once" in err for err in data["errors"])

    bad_four = copy.deepcopy(saved)
    bad_four["decision"]["bounded"]["evaluators"].extend([
        {"id": "sol", "agent": "codex", "model": "sol", "effort": "high", "percent": 20},
        {"id": "opus", "agent": "claude", "model": "opus", "effort": "high", "percent": 20},
    ])
    status, data = _post(port, "/api/settings", {"expected_revision": 1, "settings": bad_four})
    assert status == 400
    assert any("Ask all allows at most 3 models" in err for err in data["errors"])


def test_ask_all_page_js_toggle_hide_disable_and_keep_percents(tmp_path: Path) -> None:
    import shutil

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", dashboard_server._PAGE_HTML, re.S)
    assert scripts
    state = dashboard_server.build_state(tmp_path)
    state["settings"]["review_mix"]["hosts"]["claude"] = [
        {"id": "neon", "agent": "antigravity", "model": "neon", "effort": "xhigh", "percent": 60},
        {"id": "hydrogen", "agent": "antigravity", "model": "hydrogen", "effort": "high", "percent": 40},
    ]
    harness = """
const assert = require('assert');
const fs = require('fs');
const initialState = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const pageScript = fs.readFileSync(process.argv[3], 'utf8');

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.id = '';
    this.className = '';
    this._text = '';
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this.disabled = false;
    this.checked = false;
    this.value = '';
    this.type = '';
    this.selected = false;
    this.label = '';
    this.min = '';
    this.max = '';
    this.step = '';
    this.placeholder = '';
  }
  set textContent(v) {
    this._text = String(v);
    if (this._text === '') this.children = [];
  }
  get textContent() { return this._text; }
  appendChild(ch) { this.children.push(ch); return ch; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { for (const fn of (this.listeners.click || [])) fn({ target: this }); }
  findAll(pred) {
    let out = pred(this) ? [this] : [];
    for (const c of this.children) out = out.concat(c.findAll(pred));
    return out;
  }
}

const ids = {};
for (const id of [
  'header-meta', 'token-banner', 'hosts-container', 'review-container',
  'decision-container', 'expensive-container', 'save-settings-btn',
  'reload-state-btn', 'settings-status', 'labour-enabled', 'dec-fable'
]) {
  const el = new El(id === 'save-settings-btn' || id === 'reload-state-btn' ? 'button' : 'div');
  el.id = id;
  ids[id] = el;
}

const savedPayloads = [];
global.document = {
  createElement: (tag) => new El(tag),
  getElementById: (id) => ids[id] || null,
};
global.window = {
  location: { hash: '#t=test-token' },
  setInterval: () => 1,
  setTimeout: () => 1,
};
global.fetch = async (url, opts) => {
  if (url === '/api/heartbeat') return { status: 200, ok: true, async json() { return { ok: true }; } };
  if (url === '/api/state') return { status: 200, ok: true, async json() { return initialState; } };
  if (url === '/api/settings') {
    const body = JSON.parse(opts.body);
    savedPayloads.push(body);
    return { status: 200, ok: true, async json() { return { ok: true, state: Object.assign({}, initialState, { revision: 1, settings: body.settings }) }; } };
  }
  throw new Error('unexpected fetch ' + url);
};

eval(pageScript);

setImmediate(async () => {
  try {
    const labourSwitches = ids['hosts-container'].findAll(e => e.className === 'mode-switch');
    assert.strictEqual(labourSwitches.length, 0);

    const reviewCards = ids['review-container'].children;
    assert.strictEqual(reviewCards.length, 3);
    const reviewSwitches = ids['review-container'].findAll(e => e.className === 'mode-switch');
    assert.strictEqual(reviewSwitches.length, 3);

    const decSwitches = ids['decision-container'].findAll(e => e.className === 'mode-switch');
    assert.strictEqual(decSwitches.length, 3);

    // Switch Review -> Claude to Ask all.
    const claudeCard = () => ids['review-container'].children[0];
    const claudeAskBtn = claudeCard().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Ask all')[0];
    claudeAskBtn.click();

    assert.strictEqual(claudeCard().findAll(e => e.className === 'mode-hint')[0].textContent, 'Every model here reviews each piece of work.');
    assert.strictEqual(claudeCard().findAll(e => e.className === 'total-pill hidden').length, 1);
    assert.strictEqual(claudeCard().findAll(e => e.className === 'slot-slider-wrap hidden').length, 2);
    assert.strictEqual(ids['save-settings-btn'].disabled, false);

    // Add slot up to 3, verify disabled at 3.
    let addBtn = claudeCard().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Add slot')[0];
    assert.strictEqual(addBtn.disabled, false);
    addBtn.click();
    addBtn = claudeCard().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Add slot')[0];
    assert.strictEqual(claudeCard().findAll(e => e.className === 'slot-row').length, 3);
    assert.strictEqual(addBtn.disabled, true);

    // Switch Decision -> Bounded Evaluator to Ask all and check hint + Add slot cap.
    const boundedCard = () => ids['decision-container'].children[0];
    const evalWrap = () => boundedCard().children[1];
    evalWrap().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Ask all')[0].click();
    assert.strictEqual(evalWrap().findAll(e => e.className === 'mode-hint')[0].textContent, 'Every evaluator here answers each decision; the final verdict reads them all.');
    evalWrap().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Add slot')[0].click();
    evalWrap().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Add slot')[0].click();
    assert.strictEqual(evalWrap().findAll(e => e.className === 'slot-row').length, 3);
    assert.strictEqual(evalWrap().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Add slot')[0].disabled, true);

    // Save settings sends review_mix.modes and evaluator_mode.
    ids['save-settings-btn'].click();
    await new Promise(r => setImmediate(r));
    assert.strictEqual(savedPayloads.length, 1);
    assert.strictEqual(savedPayloads[0].settings.review_mix.modes.claude, 'all');
    assert.strictEqual(savedPayloads[0].settings.decision.bounded.evaluator_mode, 'all');

    // Switch Review -> Claude back to Split the work and verify kept percents return.
    claudeCard().findAll(e => e.tagName === 'BUTTON' && e.textContent === 'Split the work')[0].click();
    assert.strictEqual(claudeCard().findAll(e => e.className === 'mode-hint').length, 0);
    assert.strictEqual(claudeCard().findAll(e => e.className === 'slot-slider-wrap').length, 3);
    const numVals = claudeCard().findAll(e => e.className === 'slot-num').map(e => e.value);
    assert.deepStrictEqual(numVals, ['60', '40', '0']);
    assert.strictEqual(claudeCard().findAll(e => e.className === 'total-pill total-ok').length, 1);
  } catch (err) {
    console.error(err);
    process.exit(1);
  }
});
"""
    state_file = tmp_path / "state.json"
    js_file = tmp_path / "page.js"
    harness_file = tmp_path / "harness.js"
    state_file.write_text(json.dumps(state), encoding="utf-8")
    js_file.write_text("\n;\n".join(scripts), encoding="utf-8")
    harness_file.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness_file), str(state_file), str(js_file)],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert proc.returncode == 0, (proc.stdout or "") + (proc.stderr or "")


