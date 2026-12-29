# -*- coding: utf-8 -*-
"""Direct HTTP transport: classification, caps, deadlines, policy.

Everything is offline: safe_urlopen is replaced by fakes. The transport must
be no weaker than the reader path it shares a threat model with.
"""

import io
import urllib.error

import pytest

from iralens import fetch as fetch_mod
from iralens.errors import (
    ExtractionError,
    OperationTimeoutError,
    PageUnavailableError,
    RateLimitedError,
    SecurityBlockedError,
)
from iralens.fetch import fetch_search_page, fetch_url_text


class FakeResponse:
    def __init__(self, body: bytes, chunk: int = 64 * 1024):
        self._buf = io.BytesIO(body)
        self._chunk = chunk

    def read(self, n=-1):
        size = self._chunk if n < 0 else min(n, self._chunk)
        return self._buf.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class EndlessResponse:
    def __init__(self, chunk: int = 1, fill: bytes = b"a"):
        self._chunk = chunk
        self._fill = fill

    def read(self, n=-1):
        return self._fill * self._chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _patch(monkeypatch, response=None, error=None, seen=None):
    # Mirrors the real signature, including the documented private-host allowlist
    # switch, so a change to the transport contract fails loudly here.
    def fake_urlopen(url, *, timeout=30, headers=None, data=None, allow_private_hosts=False,
                     same_origin_redirects=False):
        if seen is not None:
            seen.append((url, headers))
        if error is not None:
            raise error
        return response

    monkeypatch.setattr(fetch_mod, "safe_urlopen", fake_urlopen)


def test_fetch_returns_decoded_text(monkeypatch):
    _patch(monkeypatch, response=FakeResponse("<html><p>hello</p></html>".encode()))
    assert fetch_search_page("https://example.org/serp") == "<html><p>hello</p></html>"


def test_fetch_sends_browser_like_user_agent(monkeypatch):
    seen = []
    _patch(monkeypatch, response=FakeResponse(b"page"), seen=seen)
    fetch_search_page("https://example.org/serp")
    headers = seen[0][1]
    assert "Mozilla" in headers["User-Agent"]
    assert "text/html" in headers["Accept"]


def test_response_size_cap_enforced(monkeypatch):
    _patch(monkeypatch, response=EndlessResponse(chunk=1024))
    with pytest.raises(ExtractionError) as exc:
        fetch_url_text("https://example.org/huge", max_bytes=1024 * 1024,
                       deadline_seconds=60)
    assert exc.value.detail == "response_too_large"


def test_slow_drip_hits_total_deadline(monkeypatch):
    class FakeTime:
        def __init__(self):
            self.now = 1000.0

        def monotonic(self):
            self.now += 0.2  # every loop iteration costs 0.2s of fake time
            return self.now

    monkeypatch.setattr(fetch_mod.time, "monotonic", FakeTime().monotonic)
    _patch(monkeypatch, response=EndlessResponse(chunk=1))
    with pytest.raises(OperationTimeoutError) as exc:
        fetch_url_text("https://example.org/drip", max_bytes=1024 * 1024,
                       deadline_seconds=1.0)
    assert exc.value.detail == "slow_response_deadline"


@pytest.mark.parametrize("code,detail", [
    (404, "http_404"),
    (403, "http_403"),
    (429, "http_429"),
    (503, "http_503"),
])
def test_http_errors_classified_by_status(monkeypatch, code, detail):
    err = urllib.error.HTTPError("https://example.org/x", code, "err", {}, None)
    _patch(monkeypatch, error=err)
    with pytest.raises(PageUnavailableError) as exc:
        fetch_url_text("https://example.org/x")
    assert exc.value.detail == detail


def test_403_with_empty_rate_limit_header_is_typed_as_rate_limited(monkeypatch):
    err = urllib.error.HTTPError(
        "https://api.github.com/search/repositories", 403, "Forbidden",
        {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "2000000000"}, None,
    )
    _patch(monkeypatch, error=err)
    with pytest.raises(RateLimitedError) as exc:
        fetch_url_text("https://api.github.com/search/repositories")
    assert exc.value.detail == "http_403_rate_limited"
    assert exc.value.retry_after is not None and exc.value.retry_after > 0


def test_timeout_is_operation_timeout(monkeypatch):
    _patch(monkeypatch, error=urllib.error.URLError("timed out"))
    with pytest.raises(OperationTimeoutError):
        fetch_url_text("https://example.org/slow")


def test_policy_blocks_propagate_unchanged(monkeypatch):
    """The SSRF guard must never be swallowed into a generic fetch error."""
    _patch(monkeypatch, error=SecurityBlockedError("private target", detail="ssrf"))
    with pytest.raises(SecurityBlockedError):
        fetch_url_text("http://169.254.169.254/latest/meta-data/")
    _patch(monkeypatch, error=ValueError("only public HTTP(S) URLs are allowed"))
    with pytest.raises(ValueError):
        fetch_url_text("http://127.0.0.1/")


def test_other_network_errors_stay_page_unavailable(monkeypatch):
    _patch(monkeypatch, error=urllib.error.URLError("connection reset"))
    with pytest.raises(PageUnavailableError):
        fetch_url_text("https://example.org/x")


# ---------------------------------------------- engine-optional SERP fetch
class NoEngineCtx:
    config = None

    def engine(self):
        raise AssertionError("browser engine must not be required")


class FakeEngine:
    def __init__(self, html="<html><p>rendered</p></html>"):
        self.html = html
        self.navigated = []

    def navigate(self, url, **kw):
        self.navigated.append(url)

    def evaluate_js(self, expr):
        return self.html


class EngineCtx:
    config = None

    def __init__(self, engine):
        self._engine = engine

    def engine(self):
        return self._engine


def test_serp_fetch_works_without_browser_engine(monkeypatch):
    from iralens.search.engines.base import fetch_serp_html

    _patch(monkeypatch, response=FakeResponse(b"<html>serp results</html>"))
    html = fetch_serp_html(NoEngineCtx(), "https://example.org/serp", 10)
    assert "serp results" in html


def test_serp_fetch_falls_back_to_rendered_when_direct_fails(monkeypatch):
    from iralens.search.engines.base import fetch_serp_html

    _patch(monkeypatch, error=urllib.error.URLError("connection refused"))
    engine = FakeEngine()
    html = fetch_serp_html(EngineCtx(engine), "https://example.org/serp", 10)
    assert "rendered" in html and engine.navigated


def test_serp_fetch_raises_direct_error_when_engine_unavailable(monkeypatch):
    from iralens.errors import EngineUnavailableError
    from iralens.search.engines.base import fetch_serp_html

    class BrokenCtx:
        config = None

        def engine(self):
            raise EngineUnavailableError("engine not installed")

    _patch(monkeypatch, error=urllib.error.URLError("connection refused"))
    with pytest.raises(PageUnavailableError):
        fetch_serp_html(BrokenCtx(), "https://example.org/serp", 10)


def test_serp_block_page_triggers_rendered_fallback(monkeypatch):
    from iralens.search.engines.base import fetch_serp_html

    blocked = b"<html>unusual traffic captcha</html>"
    _patch(monkeypatch, response=FakeResponse(blocked))
    engine = FakeEngine("<html><p>real results</p></html>")
    html = fetch_serp_html(EngineCtx(engine), "https://example.org/serp", 10)
    assert "real results" in html and engine.navigated


def test_serp_policy_block_never_falls_back(monkeypatch):
    from iralens.search.engines.base import fetch_serp_html

    _patch(monkeypatch, error=SecurityBlockedError("private target", detail="ssrf"))
    engine = FakeEngine()
    with pytest.raises(SecurityBlockedError):
        fetch_serp_html(EngineCtx(engine), "http://10.0.0.1/serp", 10)
    assert engine.navigated == []


# ---------------------------------------------- stealth (curl_cffi) transport
class FakeCurlResponse:
    def __init__(self, body=b"<html>serp via curl</html>", status=200, headers=None):
        self._body = body
        self.status_code = status
        self.headers = headers or {}
        self.reason = "OK"

    def iter_content(self, chunk_size=64 * 1024):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        pass


class FakeCurlSession:
    def __init__(self, *responses):
        self.calls = []
        self._responses = list(responses) or [FakeCurlResponse()]

    def request(self, method, url, headers=None, data=None, timeout=None,
                allow_redirects=False, stream=False, resolve=None):
        self.calls.append({"method": method, "url": url, "headers": headers,
                           "data": data, "timeout": timeout,
                           "allow_redirects": allow_redirects, "resolve": resolve})
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]

    def close(self):
        pass


def _patch_curl(monkeypatch, session=None, error=None, target="chrome124"):
    from iralens._internal.browser_engine import transport as transport_mod

    def fake_make(major=None):
        return session, error, target

    monkeypatch.setattr(transport_mod, "_make_curl_session", fake_make)


def test_stealth_setting_defaults_off():
    from iralens.settings import Settings

    assert Settings().search_stealth_enabled is False


def test_stealth_routes_through_curl_session_when_available(monkeypatch):
    session = FakeCurlSession()
    _patch_curl(monkeypatch, session=session)
    diagnostics = {}
    html = fetch_search_page("https://example.org/serp", stealth=True,
                             diagnostics=diagnostics)
    assert html == "<html>serp via curl</html>"
    assert len(session.calls) == 1
    call = session.calls[0]
    assert call["url"] == "https://example.org/serp"
    assert call["allow_redirects"] is False          # hops validated by IraLens
    assert "Mozilla" in call["headers"]["User-Agent"]
    assert diagnostics["stealth"]["applied"] is True
    assert diagnostics["stealth"]["requested"] is True
    assert diagnostics["stealth"]["impersonate"] == "chrome124"


def test_stealth_falls_back_and_records_when_backend_missing(monkeypatch):
    _patch_curl(monkeypatch, session=None,
                error="curl_cffi is not installed (ImportError)")
    _patch(monkeypatch, response=FakeResponse(b"<html>plain</html>"))
    diagnostics = {}
    html = fetch_search_page("https://example.org/serp", stealth=True,
                             diagnostics=diagnostics)
    assert html == "<html>plain</html>"
    assert diagnostics["stealth"]["applied"] is False
    assert "not installed" in diagnostics["stealth"]["reason"]


def test_stealth_falls_back_when_builder_raises(monkeypatch):
    """Stealth requested but unavailable must never raise out of the fetch."""
    from iralens._internal.browser_engine import transport as transport_mod

    def boom(major=None):
        raise ImportError("No module named 'curl_cffi'")

    monkeypatch.setattr(transport_mod, "_make_curl_session", boom)
    _patch(monkeypatch, response=FakeResponse(b"<html>plain</html>"))
    diagnostics = {}
    assert fetch_search_page("https://example.org/serp", stealth=True,
                             diagnostics=diagnostics) == "<html>plain</html>"
    assert diagnostics["stealth"]["applied"] is False


def test_stealth_ssrf_rejected_before_any_curl_request(monkeypatch):
    session = FakeCurlSession()
    _patch_curl(monkeypatch, session=session)
    with pytest.raises(ValueError):
        fetch_search_page("https://127.0.0.1/serp", stealth=True)
    assert session.calls == []               # policy runs before transport
    # The standard path rejects the same target the same way.
    with pytest.raises(ValueError):
        fetch_search_page("http://127.0.0.1/serp", stealth=False)


def test_stealth_redirect_to_private_target_rejected(monkeypatch):
    session = FakeCurlSession(FakeCurlResponse(
        b"", status=302, headers={"Location": "http://127.0.0.1/evil"}),
        FakeCurlResponse())
    _patch_curl(monkeypatch, session=session)
    with pytest.raises((ValueError, SecurityBlockedError)):
        fetch_search_page("https://example.org/serp", stealth=True)
    assert len(session.calls) == 1           # second hop never requested


def test_stealth_redirect_downgrade_rejected(monkeypatch):
    session = FakeCurlSession(FakeCurlResponse(
        b"", status=302, headers={"Location": "http://example.org/plain"}),
        FakeCurlResponse())
    _patch_curl(monkeypatch, session=session)
    with pytest.raises(SecurityBlockedError):
        fetch_search_page("https://example.org/serp", stealth=True)
    assert len(session.calls) == 1


def test_stealth_byte_cap_still_enforced(monkeypatch):
    session = FakeCurlSession(FakeCurlResponse(b"x" * 4096))
    _patch_curl(monkeypatch, session=session)
    with pytest.raises(ExtractionError) as exc:
        fetch_search_page("https://example.org/serp", stealth=True, max_bytes=1024)
    assert exc.value.detail == "response_too_large"


def test_stealth_env_opt_in(monkeypatch):
    session = FakeCurlSession()
    _patch_curl(monkeypatch, session=session)
    monkeypatch.setenv("IRALENS_SEARCH_STEALTH_ENABLED", "true")
    assert "curl" in fetch_search_page("https://example.org/serp")
    assert session.calls


def test_stealth_off_by_default_uses_standard_transport(monkeypatch):
    session = FakeCurlSession()
    _patch_curl(monkeypatch, session=session)
    _patch(monkeypatch, response=FakeResponse(b"<html>plain</html>"))
    assert fetch_search_page("https://example.org/serp") == "<html>plain</html>"
    assert session.calls == []
