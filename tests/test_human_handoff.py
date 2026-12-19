# -*- coding: utf-8 -*-
"""Human verification handoff: offline, bounded and never auto-solved."""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from iralens import HumanVerificationRequiredError, IraLens, VerificationRequiredError
from iralens._internal.browser_engine import captcha
from iralens._internal.browser_engine.runtime import ObscuraNativeEngine
from iralens._internal.browser_engine.screenshot import from_html, render_screenshot
from iralens.config import Config
from iralens.errors import InvalidInputError
from iralens.handoff import ABORTED, FAILED, PENDING, RESOLVED, SUCCEEDED, TIMED_OUT, ChallengeStore
from iralens.mcp_server import MCPServer, TOOLS
from iralens.model import Artifact
from iralens.research import ResearchPlanner
from iralens.research.schema import ResearchOptions
from iralens.search.schema import RankedResult, SearchResponse
from iralens.session import Session
from iralens.settings import Settings

URL = "https://fixture.example/page"
CHALLENGE = {"kind": "captcha", "provider": "recaptcha", "marker": "g-recaptcha", "page_url": URL, "http_status": 200}
WALL = b'''<!doctype html><html><head><title>Verify</title></head><body>
<h1>Verify you are human</h1><div class="g-recaptcha" data-sitekey="abcdefghijklmnop" data-callback="operatorCallback"></div>
<textarea name="g-recaptcha-response"></textarea>
<script>globalThis.operatorCallback=function(token){if(token==='operator-token'){document.cookie='clearance=operator; path=/';}};</script>
</body></html>'''
ARTICLE = b'''<!doctype html><html><head><title>Article</title></head><body>
<h1>Fixture article</h1><p>Solar panel efficiency reached 22 percent in field tests.</p>
</body></html>'''


def png() -> bytes:
    return render_screenshot({"title": "Verify", "items": [{"kind": "text", "text": "Solve this"}]})[0]


def store_at(tmp_path) -> ChallengeStore:
    return ChallengeStore(tmp_path / "challenges")


def fake_http(engine, *, wall_always=False):
    seen = []

    def fetch(url, **_kwargs):
        cookie = engine.context.cookie_jar.cookie_header(url)
        seen.append((url, cookie))
        if wall_always or "clearance=operator" not in cookie:
            return url, 200, "text/html; charset=utf-8", WALL, [url]
        return url, 200, "text/html; charset=utf-8", ARTICLE, [url]

    engine._fetch_http = fetch
    return seen


class Adapter:
    """The native runtime behind a small facade-compatible offline adapter."""

    def __init__(self, native):
        self.native = native

    def navigate(self, url, **kwargs):
        return self.native.navigate(url, **kwargs).to_dict()

    def pause_handoff(self, challenge, html="", **kwargs):
        return self.native.pause_handoff(challenge, html, **kwargs)

    def resume_challenge(self, handoff_id):
        return self.native.resume_challenge(handoff_id).to_dict()

    def markdown(self, max_chars=20000):
        return self.native.dispatch_tool("browser_markdown", {"max_chars": max_chars})

    def current_url_title(self):
        tab = self.native.active_tab
        return {"url": tab.current_url, "title": tab.title}

    def evaluate_js(self, expression):
        return self.native.dispatch_tool("browser_evaluate", {"expression": expression})

    def cookies_set(self, name, value, domain="", path="/", **kwargs):
        return self.native.dispatch_tool("browser_set_cookie", {"name": name, "value": value, "domain": domain, "path": path, **kwargs})

    def set_storage_state(self, state):
        return self.native.dispatch_tool("browser_set_storage_state", {"state": state})

    def storage_state(self):
        return self.native.dispatch_tool("browser_storage_state", {})

    def health(self):
        return {"status": "ok"}

    def handoff_status(self):
        return {"supported": True, "screenshot": "dom"}

    def close(self):
        self.native.close()


def facade(tmp_path, native):
    lens = IraLens(Config(tmp_path / "config.yaml"), Session(tmp_path / "state"),
                   challenge_store=native.context.human_solver.store)
    lens._engine = Adapter(native)
    return lens


def ranked(url):
    return RankedResult(title="Solar panel efficiency", url=url, canonical_url=url,
                        snippet="Solar panel efficiency reached 22 percent in tests.", score=0.8,
                        score_breakdown={"relevance": 1.0}, engines=["fixture"], engine_ranks={"fixture": 1},
                        published_at=None, date_status="unknown", queries=[], security_flags=[])


def response(query, results):
    return SearchResponse(query=query, results=results, queries=[], outcomes=[], fallbacks=[], filters={},
                          cache={}, dedup_log=[], no_results_reason="none" if results else "no_results")


def test_store_is_private_durable_and_never_echoes_answers(tmp_path):
    store = store_at(tmp_path)
    record = store.create({**CHALLENGE, "page_url": "https://user:secret@fixture.example/page?token=private", "sitekey": "not-public"}, png())
    handoff_id = record["handoff_id"]
    assert len(handoff_id) == 32 and record["status"] == PENDING
    assert set(record["challenge"]) == {"kind", "provider", "marker", "page_url", "http_status"}
    assert "secret" not in record["challenge"]["page_url"] and "private" not in record["challenge"]["page_url"]
    assert "not-public" not in json.dumps(record)
    path = Path(record["screenshot_path"])
    assert path.parent == store.directory / handoff_id
    assert path.read_bytes().startswith(b"\x89PNG")
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    other = store_at(tmp_path)
    assert other.get(handoff_id)["status"] == PENDING
    assert other.resolve(handoff_id, answer="operator-secret")["status"] == RESOLVED
    assert "operator-secret" not in json.dumps(other.get(handoff_id))
    assert other.consume(handoff_id) == {"answer": "operator-secret"}
    assert other.consume(handoff_id) == {}
    assert other.resolve(handoff_id, answer="operator-secret")["status"] == RESOLVED
    with pytest.raises(InvalidInputError):
        other.resolve(handoff_id, answer="different")
    assert not (path.parent / ".response").exists()


def test_timeout_abort_and_invalid_ids_are_typed(tmp_path):
    store = store_at(tmp_path)
    record = store.create(CHALLENGE, png(), timeout=0)
    assert store.get(record["handoff_id"])["status"] == TIMED_OUT
    with pytest.raises(InvalidInputError):
        store.resolve(record["handoff_id"], done=True)
    fallback = store.fallback(store.get(record["handoff_id"]))
    assert isinstance(fallback, VerificationRequiredError)
    assert fallback.to_dict()["verification"]["solver"] == "human-operator"
    assert fallback.to_dict()["verification"]["outcome"] == "failed"
    another = store.create(CHALLENGE, png())
    assert store.abort(another["handoff_id"])["status"] == ABORTED
    assert store.abort(another["handoff_id"])["status"] == ABORTED
    with pytest.raises(InvalidInputError):
        store.get("../../bad")
    with pytest.raises(InvalidInputError):
        store.create({**CHALLENGE, "kind": "auth_required"}, png())


def test_human_solver_is_explicit_and_reuses_pending_id(tmp_path):
    store = store_at(tmp_path)
    solver = captcha.HumanSolver(store=store, screenshot=png, timeout=1)
    assert isinstance(solver, captcha.Solver) and solver.name == "human-operator"
    info = captcha.ChallengeInfo(kind="captcha", provider="recaptcha", page_url=URL)
    with pytest.raises(HumanVerificationRequiredError) as first:
        solver.solve(info)
    with pytest.raises(HumanVerificationRequiredError) as second:
        solver.solve(info)
    assert first.value.handoff_id == second.value.handoff_id
    assert "challenge_resolve" in first.value.resume_hint
    solver.resolve(first.value.handoff_id, done=True)
    assert solver.wait(first.value.handoff_id) == ""
    with pytest.raises(captcha.SolverError):
        solver.pause(captcha.ChallengeInfo(kind="access_denied", page_url=URL))


def test_human_solver_callback_and_short_wait(tmp_path):
    store = store_at(tmp_path)
    callback = captcha.HumanSolver(store=store, screenshot=png, callback=lambda e: "human-answer", blocking=True)
    assert callback.solve(captcha.ChallengeInfo(kind="bot_challenge", page_url=URL)) == "human-answer"
    waiting = captcha.HumanSolver(store=store, screenshot=png, blocking=True, timeout=0.03, poll_interval=0.01)
    with pytest.raises(captcha.SolverError):
        waiting.solve(captcha.ChallengeInfo(kind="captcha", page_url=URL + "/other"))


def test_error_scrubs_credentials_and_exposes_only_public_challenge():
    error = HumanVerificationRequiredError(handoff_id="abc", screenshot_path="/tmp/screenshot.png",
        challenge={**CHALLENGE, "page_url": "https://user:password@fixture.example/x?token=private", "sitekey": "not-public"},
        resume_hint="visit https://user:password@fixture.example/x?token=private", instruction="token=private")
    blob = json.dumps(error.to_dict())
    assert "password" not in blob and "private" not in blob and "not-public" not in blob
    assert isinstance(error, VerificationRequiredError)
    assert error.challenge["kind"] == "captcha"


def test_screenshot_captures_visible_dom_images_and_warns_on_iframe():
    capture = from_html('<html><head><title>Verify</title></head><body><div hidden><div>hidden-token</div></div>'
                        '<h1>Visible</h1><textarea>prefilled-secret</textarea><iframe title="Challenge"></iframe></body></html>')
    assert "hidden-token" not in json.dumps(capture) and "prefilled-secret" not in json.dumps(capture)
    image = io.BytesIO()
    Image.new("RGB", (20, 20), "red").save(image, format="PNG")
    data = "data:image/png;base64," + base64.b64encode(image.getvalue()).decode()
    capture["items"].append({"kind": "image", "src": data})
    raw, warnings = render_screenshot(capture)
    assert raw.startswith(b"\x89PNG") and any("iframe" in w for w in warnings)
    assert Image.open(io.BytesIO(raw)).size == (960, 720)


def test_runtime_human_answer_refetches_same_session_and_is_idempotent(tmp_path):
    engine = ObscuraNativeEngine()
    engine.context.human_solver.store = store_at(tmp_path)
    seen = fake_http(engine)
    try:
        with pytest.raises(HumanVerificationRequiredError) as caught:
            engine.navigate(URL)
        error = caught.value
        assert Path(error.screenshot_path).is_file()
        assert engine._human_handoffs[error.handoff_id][0] is engine.active_tab
        engine.context.human_solver.store.resolve(error.handoff_id, answer="operator-token")
        result = engine.resume_challenge(error.handoff_id)
        assert result.ok and result.challenge["solver"] == "human-operator"
        assert result.challenge["outcome"] == "solved"
        assert datetime.fromisoformat(result.challenge["read_after_operator_verification_at"].replace("Z", "+00:00"))
        assert len(seen) == 2 and "clearance=operator" in seen[-1][1]
        assert engine.resume_challenge(error.handoff_id) is result
        record = engine.context.human_solver.store.get(error.handoff_id)
        assert record["status"] == SUCCEEDED and "operator-token" not in json.dumps(record)
    finally:
        engine.close()


def test_runtime_done_and_cookie_import_refetches_and_failed_refetch_is_typed(tmp_path):
    engine = ObscuraNativeEngine(handoff="ask")
    store = engine.context.human_solver.store = store_at(tmp_path)
    fake_http(engine)
    try:
        with pytest.raises(HumanVerificationRequiredError) as caught:
            engine.navigate(URL)
        store.resolve(caught.value.handoff_id, done=True, cookies=[{"name": "clearance", "value": "operator", "domain": "fixture.example", "path": "/"}])
        assert engine.resume_challenge(caught.value.handoff_id).ok
    finally:
        engine.close()
    failing = ObscuraNativeEngine(handoff="ask")
    failing.context.human_solver.store = store_at(tmp_path / "failed")
    fake_http(failing, wall_always=True)
    try:
        with pytest.raises(HumanVerificationRequiredError) as caught:
            failing.navigate(URL)
        failing.context.human_solver.store.resolve(caught.value.handoff_id, done=True)
        with pytest.raises(VerificationRequiredError) as failure:
            failing.resume_challenge(caught.value.handoff_id)
        assert failure.value.to_dict()["verification"]["solver"] == "human-operator"
        assert failing.context.human_solver.store.get(caught.value.handoff_id)["status"] == FAILED
        assert "read_after_operator_verification_at" not in failing.context.human_solver.store.get(caught.value.handoff_id)
    finally:
        failing.close()


def test_auth_and_access_denied_never_pause(tmp_path):
    engine = ObscuraNativeEngine(handoff="ask")
    engine.context.human_solver.store = store_at(tmp_path)
    engine._fetch_http = lambda url, **_kwargs: (url, 401, "text/html", b'<html><body><a href="/login">Sign in to continue</a></body></html>', [url])
    try:
        with pytest.raises(VerificationRequiredError) as caught:
            engine.navigate(URL)
        assert not isinstance(caught.value, HumanVerificationRequiredError)
        assert caught.value.verdict.kind == "auth_required"
        assert engine.context.human_solver.store.list() == []
    finally:
        engine.close()


def test_python_callback_records_timestamp_and_scrubs_answer(tmp_path):
    native = ObscuraNativeEngine(handoff="ask")
    native.context.human_solver.store = store_at(tmp_path)
    fake_http(native)
    lens = facade(tmp_path, native)
    seen = []
    try:
        artifact = lens.read(URL, mode="browser", handoff="ask", handoff_callback=lambda e: (seen.append(e.handoff_id), "operator-token")[1])
        assert "Solar panel" in artifact.content
        assert artifact.provenance["read_after_operator_verification_at"]
        assert artifact.provenance["handoff_id"] == seen[0]
        assert artifact.metadata["challenge"]["solver"] == "human-operator"
        assert "operator-token" not in artifact.to_json()
    finally:
        lens.close()


def test_python_blocking_wait_can_be_resolved_from_another_thread(tmp_path):
    native = ObscuraNativeEngine(handoff="ask")
    native.context.human_solver.store = store_at(tmp_path)
    fake_http(native)
    lens = facade(tmp_path, native)
    output = []

    def operator(error):
        thread = threading.Thread(target=lambda: (time.sleep(0.05), lens.challenge_resolve(error.handoff_id, done=True,
            cookies=[{"name": "clearance", "value": "operator", "domain": "fixture.example", "path": "/"}])), daemon=True)
        thread.start()
        output.append(error.handoff_id)

    try:
        artifact = lens.read(URL, mode="browser", handoff="ask", handoff_wait=True, handoff_timeout=2, handoff_callback=operator)
        assert artifact.provenance["handoff_id"] == output[0]
    finally:
        lens.close()


def test_mcp_pause_resolve_and_status_keep_original_operation(tmp_path):
    native = ObscuraNativeEngine(handoff="ask")
    native.context.human_solver.store = store_at(tmp_path)
    fake_http(native)
    lens = facade(tmp_path, native)
    server = MCPServer()
    server.hil = lens
    def call(name, args):
        return server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})["result"]
    try:
        assert {"challenge_status", "challenge_resolve", "challenge_abort"} <= {tool["name"] for tool in TOOLS}
        paused = call("read", {"url": URL, "mode": "browser"})
        assert paused["isError"] is False
        error = json.loads(paused["content"][0]["text"])
        assert error["error"] == "human_verification_required"
        handoff_id = error["handoff_id"]
        result = call("challenge_resolve", {"handoff_id": handoff_id, "answer": "operator-token"})
        assert json.loads(result["content"][0]["text"])["status"] in (RESOLVED, SUCCEEDED)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status = json.loads(call("challenge_status", {"handoff_id": handoff_id})["content"][0]["text"])
            if status.get("operation", {}).get("status") == "completed":
                break
            time.sleep(0.02)
        assert status["status"] == SUCCEEDED
        assert status["operation"]["result"]["provenance"]["read_after_operator_verification_at"]
        assert "operator-token" not in json.dumps(status)
    finally:
        lens.close()


def test_research_records_operator_timestamp_and_replay(tmp_path):
    stamp = datetime.now().astimezone().isoformat()
    result = ranked(URL)
    artifact = Artifact(title="Solar", url=URL, source="web", content="Solar panel efficiency reached 22 percent in tests.",
                        provenance={"read_after_operator_verification_at": stamp, "handoff_id": "abc", "challenge": {"solver": "human-operator"}})
    planner = ResearchPlanner(Settings(), lambda q: response(q, [result]), reader=lambda url: artifact)
    report = planner.run("solar panel efficiency", ResearchOptions(max_rounds=1, min_sources=1, read_top_n=1))
    source = report.sources[0]
    assert source["operator_verified"] and source["read_after_operator_verification_at"] == stamp
    node = next(n for n in report.provenance["nodes"] if n["kind"] == "source")
    assert node["read_after_operator_verification_at"] == stamp
    replay = ResearchPlanner.replay(report.to_dict(), Settings())
    assert replay.sources[0]["read_after_operator_verification_at"] == stamp


def test_research_aborted_source_is_honest_and_other_sources_continue(tmp_path, monkeypatch):
    native = ObscuraNativeEngine(handoff="ask")
    native.context.human_solver.store = store_at(tmp_path)
    lens = facade(tmp_path, native)
    from iralens.sources import get_source
    web = get_source("web")
    urls = [URL, "https://other.example/article"]
    monkeypatch.setattr(lens, "_search_engine", lambda: type("Engine", (), {"search": lambda self, query, **kwargs: response(query, [ranked(u) for u in urls])})())
    def reader(url, context, mode="auto", max_chars=20000):
        if url == URL:
            record = lens.challenge_store.create(CHALLENGE, png())
            raise lens.challenge_store.error(record)
        return Artifact(title="Solar", url=url, source="web", content="Solar panel efficiency reached 22 percent in tests.")
    monkeypatch.setattr(web, "read_url", reader)
    try:
        report = lens.research("solar panel efficiency", options={"max_rounds": 1, "min_sources": 3, "read_top_n": 2},
                               handoff="ask", handoff_callback=lambda e: False)
        assert [s["read_status"] for s in report.sources] == ["read_failed", "read"]
        assert report.trace["page_metadata"][URL]["error"]["error"] == "verification_required"
        assert any("could not be read" in x for x in report.limitations)
    finally:
        lens.close()


def test_cli_challenges_cross_process_and_json(tmp_path):
    from iralens.cli import build_parser
    args = build_parser().parse_args(["read", URL, "--handoff", "ask", "--handoff-timeout", "2", "--json"])
    assert args.handoff == "ask" and args.handoff_timeout == 2 and args.json
    assert build_parser().parse_args(["read", URL, "--handoff", "on"]).handoff == "on"
    assert build_parser().parse_args(["read", URL, "--handoff", "off"]).handoff == "off"
    assert build_parser().parse_args(["read", URL]).handoff is None
    assert build_parser().parse_args(["challenges", "resolve", "abc", "--done", "--json"]).done
    store = ChallengeStore(tmp_path / "challenges")
    record = store.create(CHALLENGE, png())
    env = {**os.environ, "IRALENS_HOME": str(tmp_path)}
    command = [sys.executable, "-m", "iralens", "challenges"]
    listed = subprocess.run(command + ["list", "--json"], env=env, capture_output=True, text=True, timeout=20)
    assert listed.returncode == 0 and json.loads(listed.stdout)[0]["handoff_id"] == record["handoff_id"]
    resolved = subprocess.run(command + ["resolve", record["handoff_id"], "--answer", "operator-token", "--json"],
                              env=env, capture_output=True, text=True, timeout=20)
    assert resolved.returncode == 0 and "operator-token" not in resolved.stdout
    assert store.consume(record["handoff_id"]) == {"answer": "operator-token"}
    another = store.create(CHALLENGE, png())
    aborted = subprocess.run(command + ["abort", another["handoff_id"], "--json"], env=env, capture_output=True, text=True, timeout=20)
    assert aborted.returncode == 0 and json.loads(aborted.stdout)["status"] == ABORTED


def test_static_http_403_challenge_is_typed_and_ask_escalates(tmp_path, monkeypatch):
    import urllib.error
    from iralens.sources import web

    class Context:
        def __init__(self):
            self.config = Config(tmp_path / "config.yaml")
            self.calls = []
        def handoff_options(self):
            return {"handoff_timeout": 5}  # omit the mode to exercise the default
        def engine(self):
            return self
        def navigate(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return {"status_code": 200, "challenge": {"kind": "none"}}
        def pause_handoff(self, challenge, html="", **kwargs):
            assert challenge["kind"] == "bot_challenge" and "Just a moment" in html
            raise HumanVerificationRequiredError(handoff_id="abc", screenshot_path="/tmp/x.png", challenge=challenge)

    def denied(*args, **kwargs):
        raise urllib.error.HTTPError(URL, 403, "Forbidden", {"Content-Type": "text/html"}, io.BytesIO(b'<html><title>Just a moment</title><body>Performing security verification</body></html>'))

    monkeypatch.setattr(web, "safe_urlopen", denied)
    context = Context()
    with pytest.raises(HumanVerificationRequiredError):
        web.WebSource().read_url(URL, context, mode="static")
    assert context.calls[0][1]["handoff"] == "ask"


def test_config_aliases_and_doctor_honesty(tmp_path, monkeypatch):
    config = Config(tmp_path / "config.yaml")
    config.set("challenge.handoff", "ask")
    config.set("challenge.handoff_timeout_seconds", 12)
    assert Settings.from_config(config).challenge.handoff == "ask"
    assert Settings.from_config(config).challenge.handoff_timeout_seconds == 12
    assert config.get("challenge_handoff") == "ask"
    monkeypatch.setenv("IRALENS_CHALLENGE_HANDOFF", "off")
    assert Settings.from_config(config).challenge.handoff == "off"
    lens = IraLens(config, Session(tmp_path / "state"))
    native = ObscuraNativeEngine()
    lens._engine = Adapter(native)
    try:
        status = lens.doctor()["human_handoff"]
        assert status["supported"] is True and status["available"] is True
        assert status["enabled"] is False and status["pixel_perfect"] is False
    finally:
        lens.close()


def test_native_capability_reports_configured_mode():
    from iralens._internal.browser_engine.mcp_server import capabilities_payload
    assert capabilities_payload(handoff="ask")["human_handoff"]["mode"] == "ask"
    assert capabilities_payload()["human_handoff"]["mode"] == "ask"
    assert capabilities_payload(handoff="off")["human_handoff"]["mode"] == "off"
    assert capabilities_payload(handoff="on")["human_handoff"]["mode"] == "ask"


@pytest.mark.parametrize("options", [{}, {"handoff": "on"}])
def test_http_handoff_is_authenticated_and_screenshot_is_served(tmp_path, options):
    import http.client
    from iralens.api import APIService, create_server

    native = ObscuraNativeEngine(handoff="ask")
    native.context.human_solver.store = store_at(tmp_path)
    fake_http(native)
    lens = facade(tmp_path, native)
    service = APIService(lens)
    server = create_server("127.0.0.1", 0, api_key="test-api-token", service=service)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()

    def request(method, path, body=None, auth=True):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=4)
        headers = {"X-API-KEY": "test-api-token"} if auth else {}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        content_type = response.getheader("Content-Type", "")
        status = response.status
        conn.close()
        return status, json.loads(raw) if "application/json" in content_type else raw

    try:
        status, denied = request("GET", "/v1/challenges", auth=False)
        assert status == 401 and denied["error"] == "unauthorized"
        status, error = request("POST", "/v1/read", {"url": URL, "mode": "browser", **options})
        assert status == 202 and error["error"] == "human_verification_required"
        handoff_id = error["handoff_id"]
        assert error["screenshot_url"] == f"/v1/challenges/{handoff_id}/screenshot"
        status, screenshot = request("GET", error["screenshot_url"])
        assert status == 200 and screenshot.startswith(b"\x89PNG")
        status, listed = request("GET", "/v1/challenges")
        assert status == 200 and listed[0]["handoff_id"] == handoff_id
        status, result = request("POST", f"/v1/challenges/{handoff_id}/resolve", {"answer": "operator-token"})
        assert status == 200 and result["status"] in (RESOLVED, SUCCEEDED) and "operator-token" not in json.dumps(result)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status, result = request("GET", f"/v1/challenges/{handoff_id}")
            if result.get("operation", {}).get("status") == "completed":
                break
            time.sleep(0.02)
        assert status == 200 and result["status"] == SUCCEEDED
        assert result["operation"]["result"]["provenance"]["read_after_operator_verification_at"]
        another = lens.challenge_store.create(CHALLENGE, png())
        status, aborted = request("POST", f"/v1/challenges/{another['handoff_id']}/abort")
        assert status == 200 and aborted["status"] == ABORTED
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        lens.close()


def test_cli_ask_keeps_original_process_alive_and_cross_process_resume(tmp_path):
    env = {**os.environ, "IRALENS_HOME": str(tmp_path)}
    script = '''
from iralens import cli
from iralens.core import IraLens
from iralens._internal.browser_engine.runtime import ObscuraNativeEngine
from tests.test_human_handoff import Adapter, URL, fake_http
native = ObscuraNativeEngine(handoff="ask")
fake_http(native)
def engine(self):
    if self._engine is None:
        self._engine = Adapter(native)
    return self._engine
IraLens._engine_handle = engine
raise SystemExit(cli.main(["read", URL, "--mode", "browser", "--handoff-timeout", "8", "--json"]))
'''
    proc = subprocess.Popen([sys.executable, "-c", script], env=env, cwd=str(Path(__file__).resolve().parent.parent),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    lines = []
    id_found = threading.Event()
    ids = []

    def read_stderr():
        for line in proc.stderr:
            lines.append(line)
            if '"handoff_id"' in line and not ids:
                ids.append(line.split('"handoff_id"', 1)[1].split('"', 2)[1])
                id_found.set()

    reader = threading.Thread(target=read_stderr, daemon=True)
    reader.start()
    try:
        assert id_found.wait(10), "CLI did not announce the handoff"
        handoff_id = ids[0]
        assert proc.poll() is None
        command = [sys.executable, "-m", "iralens", "challenges"]
        status = subprocess.run(command + ["status", handoff_id, "--json"], env=env, capture_output=True, text=True, timeout=15)
        assert status.returncode == 0 and json.loads(status.stdout)["status"] == PENDING
        resolved = subprocess.run(command + ["resolve", handoff_id, "--answer", "operator-token", "--json"], env=env,
                                  capture_output=True, text=True, timeout=15)
        assert resolved.returncode == 0 and json.loads(resolved.stdout)["status"] in (RESOLVED, SUCCEEDED)
        assert "operator-token" not in resolved.stdout
        stdout, _ = proc.communicate(timeout=15)
        reader.join(timeout=2)
        assert proc.returncode == 0, "".join(lines)
        artifact = json.loads(stdout)
        assert artifact["provenance"]["handoff_id"] == handoff_id
        assert artifact["provenance"]["read_after_operator_verification_at"]
        assert "Solar panel" in artifact["content"] and "operator-token" not in stdout
        assert ChallengeStore(tmp_path / "challenges").get(handoff_id)["status"] == SUCCEEDED
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)


def test_store_preserves_first_success_timestamp_and_rejects_bad_wait(tmp_path):
    store = store_at(tmp_path)
    record = store.create(CHALLENGE, png())
    handoff_id = record["handoff_id"]
    store.resolve(handoff_id, done=True)
    stamp = "2020-01-01T00:00:00Z"  # wall-clock-ok: explicit reported timestamp, not a live-clock expectation
    first = store.finish(handoff_id, success=True, report={"read_after_operator_verification_at": stamp})
    second = store.finish(handoff_id, success=True, report={"read_after_operator_verification_at": "2021-01-01T00:00:00Z"})
    assert first["read_after_operator_verification_at"] == second["read_after_operator_verification_at"] == stamp
    for timeout in (-1, float("inf"), float("nan")):
        with pytest.raises(InvalidInputError):
            store.wait(handoff_id, timeout=timeout)


def test_research_nested_artifact_metadata_and_typed_replay(tmp_path):
    stamp = "2020-01-01T00:00:00Z"  # wall-clock-ok: replay uses an explicit recorded value
    artifact = Artifact(title="Solar", url=URL, source="web", content="Solar panel efficiency reached 22 percent.",
                        metadata={"challenge": {"solver": "human-operator", "handoff_id": "abc", "read_after_operator_verification_at": stamp}})
    planner = ResearchPlanner(Settings(), lambda q: response(q, [ranked(URL)]), reader=lambda url: artifact)
    report = planner.run("solar panel efficiency", ResearchOptions(max_rounds=1, min_sources=1, read_top_n=1))
    assert report.sources[0]["handoff_id"] == "abc" and report.sources[0]["operator_verified"]
    replay = ResearchPlanner.replay(report.to_dict(), Settings())
    assert replay.sources[0]["read_after_operator_verification_at"] == stamp

    def failed_reader(url):
        raise VerificationRequiredError("blocked", verdict={"kind": "captcha", "solver": "human-operator", "outcome": "failed"}, url=url)

    planner = ResearchPlanner(Settings(), lambda q: response(q, [ranked(URL)]), reader=failed_reader)
    report = planner.run("solar panel efficiency", ResearchOptions(max_rounds=1, min_sources=1, read_top_n=1))
    replay = ResearchPlanner.replay(report.to_dict(), Settings())
    assert replay.sources[0]["challenge"]["solver"] == "human-operator"
    assert replay.sources[0]["read_status"] == "read_failed"


def test_handoff_config_aliases_and_finite_timeout(tmp_path):
    cfg = Config(tmp_path / "config.yaml")
    cfg.set("challenge_handoff", "ask")
    cfg.set("challenge_handoff_timeout_seconds", 5)
    assert Settings.from_config(cfg).challenge.handoff == "ask"
    assert Settings.from_config(cfg).challenge.handoff_timeout_seconds == 5
    cfg.set("challenge.handoff", "off")
    assert cfg.get("challenge_handoff") == "off"
    cfg.delete("challenge.handoff")
    assert cfg.get("challenge_handoff", "off") == "off"
    for timeout in (float("nan"), float("inf"), -1):
        with pytest.raises(ValueError):
            Settings(challenge_handoff_timeout_seconds=timeout)


def test_default_handoff_is_on_and_explicit_off_overrides_it(tmp_path, monkeypatch):
    from iralens.handoff import DEFAULT_HANDOFF_MODE, normalize_handoff_mode

    assert DEFAULT_HANDOFF_MODE == "ask"
    assert normalize_handoff_mode("on") == "ask"
    assert Settings().challenge.handoff == "ask"
    config = Config(tmp_path / "config.yaml")
    lens = IraLens(config, Session(tmp_path / "state"), challenge_store=store_at(tmp_path))
    try:
        assert lens._policy().mode == "ask"
        assert lens._policy("on").mode == "ask"
        assert lens._policy("off").mode == "off"
        assert lens._context_handoff()["handoff"] == "ask"
        monkeypatch.setenv("IRALENS_CHALLENGE_HANDOFF", "off")
        assert lens._policy().mode == "off"
        assert lens._policy("on").mode == "ask"
        monkeypatch.setenv("IRALENS_CHALLENGE_HANDOFF", "on")
        assert lens._policy().mode == "ask"
        assert lens._policy("off").mode == "off"
        monkeypatch.delenv("IRALENS_CHALLENGE_HANDOFF")
        config.set("challenge.handoff", "off")
        assert lens._policy().mode == "off"
        assert lens._policy("ask").mode == "ask"
    finally:
        lens.close()


def test_python_browser_default_pauses_but_explicit_off_does_not(tmp_path):
    native = ObscuraNativeEngine()
    native.context.human_solver.store = store_at(tmp_path)
    fake_http(native)
    lens = facade(tmp_path, native)
    try:
        with pytest.raises(VerificationRequiredError) as disabled:
            lens.read(URL, mode="browser", handoff="off")
        assert not isinstance(disabled.value, HumanVerificationRequiredError)
        assert lens.challenge_store.list() == []
        with pytest.raises(HumanVerificationRequiredError) as enabled:
            lens.read(URL, mode="browser")
        assert native.context.handoff == "ask"
        assert lens.challenge_store.get(enabled.value.handoff_id)["status"] == PENDING
        lens.challenge_abort(enabled.value.handoff_id)
    finally:
        lens.close()


def test_native_driver_defaults_on_and_forwards_explicit_off(tmp_path):
    from iralens.engine.native import BrowserEngine

    calls = []
    engine = BrowserEngine(Config(tmp_path / "config.yaml"))
    engine.call = lambda name, args, **kw: calls.append((name, args)) or {}
    engine.navigate(URL)
    assert calls[-1][1]["handoff"] == "ask"
    engine.navigate(URL, handoff="off")
    assert calls[-1][1]["handoff"] == "off"
    engine.navigate(URL, handoff="on")
    assert calls[-1][1]["handoff"] == "ask"
    engine.config.set("challenge.handoff", "off")
    engine.navigate(URL)
    assert calls[-1][1]["handoff"] == "off"


def test_search_rendered_fallback_does_not_create_handoff():
    from iralens.search.engines.base import fetch_rendered_html

    calls = []

    class Engine:
        def navigate(self, url, **kwargs):
            calls.append(kwargs)

        def evaluate_js(self, expression):
            return "<html></html>"

    class Context:
        def engine(self):
            return Engine()

    assert fetch_rendered_html(Context(), URL, 10) == "<html></html>"
    assert calls[0]["handoff"] == "off"


def test_reddit_browser_handoff_resumes_in_the_same_tab(tmp_path, monkeypatch):
    from iralens.sources import reddit

    class NotInstalled:
        installed = False
        ready = False

    monkeypatch.setattr(reddit, "opencli_status", lambda: NotInstalled())
    url = "https://www.reddit.com/r/test/comments/abc/post"
    native = ObscuraNativeEngine()
    native.context.human_solver.store = store_at(tmp_path)
    seen = fake_http(native)
    lens = facade(tmp_path, native)
    try:
        artifact = lens.open(url, handoff_callback=lambda e: "operator-token")
        assert artifact.source == "reddit" and artifact.provenance["handoff_id"]
        assert artifact.provenance["read_after_operator_verification_at"]
        assert len(seen) == 2 and "clearance=operator" in seen[-1][1]
    finally:
        lens.close()


def test_mcp_schema_exposes_on_default_and_off_override():
    read = next(tool for tool in TOOLS if tool["name"] == "read")
    handoff = read["inputSchema"]["properties"]["handoff"]
    assert handoff["default"] == "ask" and set(handoff["enum"]) == {"ask", "off", "on"}
