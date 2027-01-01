"""Phase 1: offline contracts for keyless providers and honest failover."""
from __future__ import annotations

import base64
import json
import threading
import time
import types
import urllib.parse

import pytest

from iralens.cache import ResponseCache
from iralens.errors import ExtractionError, OperationTimeoutError, RateLimitedError, SourceUnavailableError
from iralens.provider_policy import DEFAULT_PROVIDER_INTERVALS, provider_timeout, search_deadline
from iralens.reliability import CircuitBreaker, ConcurrencyGate, PerSiteConcurrencyGate, ProviderPacer, RetryPolicy
from iralens.search.engine import SearchEngine
from iralens.search.engines import bing, brave_web, google_web, searxng
from iralens.search.engines.base import SearchBackend
from iralens.search.fallback import run_chain
from iralens.search.providers import build_default_registry, index_family
from iralens.search.providers.adapters import marginalia, mwmbl
from iralens.search.providers.base import QueryShape
from iralens.search.providers.quota import QuotaTracker
from iralens.search.schema import EngineOutcome, SearchFilters, SearchHit, SearchOptions, SearchResponse
from iralens.settings import Settings


BING = """
<div id="b_results"><article class="b_algo"><div class="b_title"><a href="/ck/a?u=a1{encoded}">
<h2>Solar <strong>research</strong></h2></a></div><div class="b_caption"><p>Useful <b>data</b>.</p></div></article>
<div class="b_algo"><h3><a href="https://example.org/second">Second result</a></h3><p>Second snippet.</p></div>
</div>"""
BRAVE_HTML = """
<div id="results"><div class="snippet" data-type="web"><h2><a class="heading-serpresult" href="https://example.org/a">Solar report</a></h2>
<div class="snippet-description">Useful <b>data</b>.</div></div>
<div class="snippet" data-type="ad"><a class="heading-serpresult" href="https://ads.example/a">Ad</a></div></div>"""
GOOGLE_HTML = """
<div id="search"><div class="g"><div class="zMzFAb"><a class="fuLhoc" href="/url?q=https%3A%2F%2Fexample.org%2Fa"><h3><span class="CVA68e">Solar <b>report</b></span></h3></a><span class="FrIlee"><span class="fYyStc">Useful <b>data</b>.</span></span></div></div></div>"""


def context(**values):
    return types.SimpleNamespace(config=values or None)


def hit(name, url, title="Solar report", snippet="Solar data"):
    return SearchHit(title=title, url=url, snippet=snippet, engine=name, position=1, query="solar")


class Backend(SearchBackend):
    def __init__(self, name, result=(), error=None, filter_error=None):
        self.name = name
        self.result = result
        self.error = error
        self.filter_error = filter_error
        self.calls = 0

    def filter_modes(self, filters):
        if self.filter_error:
            raise self.filter_error
        return {}

    def search(self, query, filters, limit, context):
        self.calls += 1
        if self.error:
            raise self.error
        return list(self.result)


def engine(tmp_path, backends, **values):
    names = tuple(b.name for b in backends)
    settings = Settings(search_engines=names, search_min_engines=2, search_mesh_enabled=False,
                        retry_base_delay_seconds=0, retry_max_delay_seconds=0, **values)
    return SearchEngine(settings, backends={b.name: b for b in backends},
                        cache=ResponseCache(tmp_path / "cache"), breaker=CircuitBreaker(3, 60),
                        pacer=ProviderPacer({}, sleep=lambda _: None))


def test_bing_modern_roots_decode_links_and_distinguish_empty_layout_and_block():
    target = "https://example.org/paper?x=1&y=2"
    encoded = base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
    page = bing.parse_results_page(BING.format(encoded=encoded))
    assert [h["url"] for h in page.hits] == [target, "https://example.org/second"]
    assert page.hits[0] == {"title": "Solar research", "url": target, "snippet": "Useful data."}
    assert bing.decode_bing_url("https://www.bing.com/ck/a?u=a1not-base64!!!") == "https://www.bing.com/ck/a?u=a1not-base64!!!"
    empty = bing.parse_results_page('<div id="b_results"><li class="b_no">No results found</li></div>')
    assert empty.empty and empty.looks_like_serp
    broken = bing.parse_results_page('<div id="b_results"><li class="b_algo"><h2>Changed</h2></li></div>')
    assert broken.looks_like_serp and not broken.empty and not broken.block
    assert bing.parse_results_page('<html>CAPTCHA unusual traffic</html>').block == "captcha"


def test_brave_html_and_embedded_json_are_parsed_without_executing_js():
    page = brave_web.parse_results_page(BRAVE_HTML)
    assert page.hits == [{"title": "Solar report", "url": "https://example.org/a",
                          "snippet": "Useful data.", "published": ""}]
    data = [{"type": "data", "data": {"body": {"response": {"web": {"results": [
        {"url": "https://example.org/a", "title": "Solar", "description": "Useful", "page_age": "2026-12-10"},
        {"url": "https://search.brave.com/search?q=x", "title": "internal"},
    ]}}}}}]
    embedded = brave_web.parse_results_page("<script>kit.start({data: " + json.dumps(data) + "})</script>")
    assert embedded.hits == [{"url": "https://example.org/a", "title": "Solar", "snippet": "Useful",
                              "published": "2026-12-10"}]
    assert brave_web.parse_results_page('<script>data: [{data:{body:{response:{web:{results:[]}}}}}]</script>').looks_like_serp
    empty = brave_web.parse_results_page('<script>data: ' + json.dumps([{"data": {"body": {"response": {"web": {"results": []}}}}}]) + '</script>')
    assert empty.empty and not empty.hits
    broken = brave_web.parse_results_page('<script>data: ' + json.dumps([{"data": {"body": {"response": {"web": {"results": [{"bad": "shape"}]}}}}}]) + '</script>')
    assert broken.looks_like_serp and not broken.empty
    assert brave_web.parse_results_page('<html>CAPTCHA unusual traffic</html>').block == "captcha"


def test_google_html_redirects_and_empty_layout_block_are_distinct():
    page = google_web.parse_results_page(GOOGLE_HTML)
    assert page.hits == [{"title": "Solar report", "url": "https://example.org/a", "snippet": "Useful data."}]
    assert google_web.decode_google_url("https://www.google.com/url?q=https%3A%2F%2Fexample.org%2Fa") == "https://example.org/a"
    assert google_web.decode_google_url("https://other.example/url?q=https%3A%2F%2Fx.test") == "https://other.example/url?q=https%3A%2F%2Fx.test"
    assert google_web.parse_results_page('<div id="search">Your search did not match any documents</div>').empty
    broken = google_web.parse_results_page('<div id="search"><div class="g"><h3>Changed</h3></div></div>')
    assert broken.looks_like_serp and not broken.empty
    assert google_web.parse_results_page('<a href="https://www.google.com/sorry/index">Try again</a>').block == "captcha"


def test_public_adapters_are_registered_with_independent_index_families():
    registry = build_default_registry()
    assert registry.get("brave-web").spec.index_family == "brave"
    assert registry.get("google-web").spec.index_family == "google"
    assert index_family("duckduckgo") == index_family("bing") == "bing"
    assert index_family("brave") == index_family("brave-web") == "brave"
    assert index_family("google-pse") == index_family("google-web") == "google"
    assert index_family("searxng") == ""
    assert "brave-web" not in Settings().search_engines
    assert "google-web" not in Settings().search_engines
    assert "mojeek" in Settings().search_engines  # P6 fan-out default


def test_public_adapter_filters_and_pagination(monkeypatch):
    calls = []
    monkeypatch.setattr(brave_web, "fetch_serp_html", lambda ctx, url, timeout: calls.append((url, timeout)) or BRAVE_HTML)
    filters = SearchFilters.build(include_domains=("example.org",), exclude_domains=("spam.test",), file_type="pdf", language="en", region="us-en")
    backend = brave_web.BraveWebBackend()
    hits = backend.search(backend.build_query("solar", filters), filters, 5, context(search_timeout_seconds=4), offset=10)
    assert hits and hits[0].engine == "brave-web"
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0][0]).query)
    assert params["q"] == ["solar site:example.org -site:spam.test filetype:pdf"]
    assert params["offset"] == ["1"] and params["ui_lang"] == ["en"]
    assert calls[0][1] == 4
    calls.clear()
    monkeypatch.setattr(google_web, "fetch_serp_html", lambda ctx, url, timeout: calls.append((url, timeout)) or GOOGLE_HTML)
    backend = google_web.GoogleWebBackend()
    assert backend.search("solar", SearchFilters.build(region="en-US"), 5, context(), offset=10)
    params = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0][0]).query)
    assert params["start"] == ["10"] and params["gl"] == ["us"]


def test_marginalia_documented_endpoint_public_key_and_bounded_pagination(monkeypatch):
    calls = []
    def fake(url, **kwargs):
        calls.append((url, kwargs))
        return json.dumps({"results": [{"url": "https://example.org/a", "title": "Solar", "description": "Useful"}]})
    monkeypatch.setattr(marginalia, "fetch_url_text", fake)
    hits = marginalia.MarginaliaBackend().search("solar", SearchFilters(), 2, context(search_timeout_seconds=3), offset=2)
    assert len(hits) == 1
    url, kwargs = calls[0]
    assert url.startswith(marginalia.ENDPOINT)
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["page"] == ["2"]
    assert kwargs["headers"]["API-Key"] == "public"
    assert kwargs["timeout"] <= 3 and kwargs["deadline_seconds"] <= 3
    assert kwargs["same_origin_redirects"] is True
    with pytest.raises(ExtractionError, match="layout"):
        marginalia.parse_marginalia_results({"results": [{"bad": "shape"}]}, "q", 5, strict=True)


def test_marginalia_404_falls_back_only_to_same_host_api_path(monkeypatch):
    calls = []
    def fake(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise SourceUnavailableError("missing", detail="http_404")
        return '{"results": []}'
    monkeypatch.setattr(marginalia, "fetch_url_text", fake)
    assert marginalia.MarginaliaBackend().search("solar", SearchFilters(), 5, None) == []
    assert calls[0].startswith(marginalia.ENDPOINT) and calls[1].startswith(marginalia.API_PATH_ENDPOINT)


def test_mwmbl_documented_v1_and_legacy_fallback_are_bounded(monkeypatch):
    calls = []
    def fake(url, **kwargs):
        calls.append((url, kwargs))
        if len(calls) == 1:
            return '<html>not the API</html>'
        return json.dumps([{"url": "https://example.org/a", "title": [{"value": "Solar"}], "extract": [{"value": "Useful"}]}])
    monkeypatch.setattr(mwmbl, "fetch_url_text", fake)
    hits = mwmbl.MwmblBackend().search("solar", SearchFilters(), 5, context(search_timeout_seconds=3))
    assert hits[0].title == "Solar" and hits[0].snippet == "Useful"
    assert calls[0][0].startswith(mwmbl.ENDPOINT) and "n=" not in calls[0][0]
    assert calls[1][0].startswith(mwmbl.LEGACY_ENDPOINT) and "n=5" in calls[1][0]
    assert all(k["timeout"] <= 3 and k["deadline_seconds"] <= 3 for _, k in calls)
    assert mwmbl.parse_mwmbl_results({"results": [{"url": "https://example.org/a", "title": "T", "content": "S"}]}, "q", 5, strict=True)[0].snippet == "S"
    with pytest.raises(ExtractionError, match="layout"):
        mwmbl.parse_mwmbl_results({"results": [{"bad": "shape"}]}, "q", 5, strict=True)


def test_searxng_strict_shapes_empty_and_upstream_failures():
    assert searxng.parse_response({"results": []}, strict=True) == []
    for payload in ([], {}, {"results": [{"bad": "shape"}]}):
        with pytest.raises(ExtractionError):
            searxng.parse_response(payload, strict=True)
    with pytest.raises(SourceUnavailableError, match="provider"):
        searxng.parse_response({"error": "upstream"}, strict=True)
    with pytest.raises(SourceUnavailableError, match="upstream"):
        searxng.parse_response({"results": [], "unresponsive_engines": [["bing", "error"]]}, strict=True)
    assert searxng.SearxngBackend._health_key("https://a.test/one") != searxng.SearxngBackend._health_key("https://a.test/two")


def test_provider_pacer_reserves_slots_and_honors_retry_after():
    now = [10.0]
    slept = []
    pacer = ProviderPacer({"a": 2}, clock=lambda: now[0], sleep=slept.append)
    assert pacer.wait("a") == 0
    assert pacer.wait("a") == 2
    assert pacer.wait("a") == 4
    assert slept == [2, 4]
    pacer.note_retry_after("a", 10)
    assert pacer.wait("a") == 10
    assert pacer.wait("b") == 0
    with pytest.raises(OperationTimeoutError):
        pacer.wait("a", deadline=11)


def test_provider_specific_concurrency_and_timeout_caps():
    gate = PerSiteConcurrencyGate(limit=3, acquire_timeout=0.01, limits={"a": 1})
    with gate.guard("a"):
        with pytest.raises(OperationTimeoutError):
            with gate.guard("a", timeout=0.01):
                pass
        with gate.guard("b"):
            pass
    assert provider_timeout("marginalia", context(search_timeout_seconds=4)) == 4
    assert provider_timeout("bing", context(search_provider_timeouts={"bing": 2})) == 2
    assert DEFAULT_PROVIDER_INTERVALS["marginalia"] >= DEFAULT_PROVIDER_INTERVALS["bing"]
    assert Settings().search_provider_retries["bing"] == 2
    assert Settings().search_provider_retries["marginalia"] == 1


def test_failover_isolates_filter_and_rate_failures_and_reports_actual_contributions(tmp_path):
    broken = Backend("broken", filter_error=ValueError("bad adapter"))
    limited = Backend("brave-web", error=RateLimitedError("rate limited", detail="http_429", retry_after=12))
    a = Backend("bing", result=[hit("bing", "https://example.org/shared"), hit("bing", "https://example.org/only", "Separate source")])
    b = Backend("mwmbl", result=[hit("mwmbl", "https://example.org/shared")])
    eng = engine(tmp_path, [broken, limited, a, b])
    response = eng.search("solar", options=SearchOptions(reformulate=False, cache="bypass"))
    assert broken.calls == 0 and limited.calls == 1
    assert [(o.engine, o.status, o.attempts) for o in response.outcomes] == [
        ("broken", "failed", 0), ("brave-web", "failed", 1), ("bing", "results", 1), ("mwmbl", "results", 1)]
    assert response.outcomes[1].kind == "rate_limited" and response.outcomes[1].retry_after == 12
    assert response.provider_contributions["bing"]["raw_hits"] == 2
    assert response.provider_contributions["bing"]["returned_results"] == 2
    assert response.provider_contributions["bing"]["exclusive_results"] == 1
    assert response.provider_contributions["mwmbl"]["shared_results"] == 1
    assert response.provider_contributions["broken"]["attempts"] == 0
    assert response.provider_contributions["broken"]["attempted_queries"] == 0
    restored = SearchResponse.from_dict(json.loads(json.dumps(response.to_dict())))
    assert restored.provider_contributions == response.provider_contributions
    assert restored.outcomes[1].retry_after == 12


def test_circuit_skip_is_not_a_provider_attempt():
    breaker = CircuitBreaker(3, 60)
    breaker.record_failure("bing", kind="captcha")
    backend = Backend("bing", result=[hit("bing", "https://example.org/a")])
    result = run_chain("q", SearchFilters(), 5, ["bing"], {"bing": backend}, None,
                       min_engines=1, policy=RetryPolicy(3, 0, 0), breaker=breaker)
    assert backend.calls == 0 and result.outcomes[0].status == "skipped"
    assert result.outcomes[0].attempts == 0


def test_global_deadline_skips_remaining_providers():
    slow = Backend("slow")
    later = Backend("later", result=[hit("later", "https://example.org/a")])
    result = run_chain("q", SearchFilters(), 5, ["slow", "later"], {"slow": slow, "later": later}, None,
                       min_engines=1, policy=RetryPolicy(3, 0, 0), deadline=time.monotonic() - 0.01)
    assert slow.calls == 0 and later.calls == 0
    assert all(o.kind == "budget_exhausted" and o.budget_scope == "search" and o.attempts == 0
               for o in result.outcomes)


def test_fair_slice_bounds_an_uncooperative_provider_and_preserves_fallback():
    release = threading.Event()
    finished = threading.Event()

    class Slow(Backend):
        def __init__(self):
            super().__init__("slow")
            self.timeout_seen = None

        def search(self, query, filters, limit, context):
            self.calls += 1
            self.timeout_seen = provider_timeout(self.name, context)
            try:
                release.wait(2)
                return []
            finally:
                finished.set()

    slow = Slow()
    later = Backend("later", result=[hit("later", "https://example.org/a")])
    breaker = CircuitBreaker(3, 60)
    gate = PerSiteConcurrencyGate(limit=1, acquire_timeout=1)
    start = time.monotonic()
    try:
        result = run_chain("q", SearchFilters(), 5, ["slow", "later"], {"slow": slow, "later": later}, None,
                           min_engines=1, policy=RetryPolicy(3, 0, 0), breaker=breaker,
                           site_gate=gate, deadline=start + 0.4)
        elapsed = time.monotonic() - start
        assert slow.calls == 1 and later.calls == 1
        assert 0 < slow.timeout_seen <= 0.21
        assert elapsed < 0.38
        assert result.succeeded == ["later"]
        assert result.outcomes[0].kind == "budget_exhausted"
        assert result.outcomes[0].budget_scope == "provider" and result.outcomes[0].attempts == 1
        assert result.outcomes[1].status == "results"
        assert result.fallbacks == [{"from": "slow", "to": "later", "reason": "budget_exhausted"}]
        assert breaker.state("slow") == "closed"
        # The abandoned worker still owns its provider slot until it exits.
        with pytest.raises(OperationTimeoutError):
            with gate.guard("slow", timeout=0.01):
                pass
    finally:
        release.set()
        assert finished.wait(1)
    with gate.guard("slow", timeout=0.1):
        pass


def test_explicit_chain_keeps_an_independent_fallback_after_a_stall(tmp_path):
    release = threading.Event()
    finished = threading.Event()

    class Slow(Backend):
        def search(self, query, filters, limit, context):
            self.calls += 1
            try:
                release.wait(2)
                return []
            finally:
                finished.set()

    # Explicitly include a non-default lane so its timeout behavior remains
    # covered without promising that this provider is a dependable default.
    names = ("bing", "marginalia", "mwmbl", "duckduckgo", "wikipedia")
    slow = Slow("marginalia")
    backends = [Backend(n, result=[hit(n, f"https://example.org/{n}")]
                        if n in ("bing", "duckduckgo") else []) for n in names if n != "marginalia"]
    backends.insert(names.index("marginalia"), slow)
    # Test a stall after one success, then provider failure and fallback.
    for b in backends:
        if b.name == "mwmbl":
            b.error = SourceUnavailableError("test outage", detail="unavailable")
    eng = engine(tmp_path, backends)
    start = time.monotonic()
    try:
        response = eng.search("solar", options=SearchOptions(reformulate=False, cache="bypass", timeout_seconds=0.8))
        assert time.monotonic() - start < 0.7
        assert slow.calls == 1
        assert response.no_results_reason == "none"
        assert response.budget["provider_slices_exhausted"] == ["marginalia"]
        assert not response.budget["exhausted"]
        outcomes = {o.engine: o for o in response.outcomes}
        assert outcomes["marginalia"].budget_scope == "provider" and outcomes["marginalia"].attempts == 1
        assert outcomes["duckduckgo"].status == "results"
        assert "wikipedia" not in outcomes
    finally:
        release.set()
        assert finished.wait(1)


def test_adapter_filter_declaration_is_bounded_without_hiding_fallback():
    release = threading.Event()
    finished = threading.Event()

    class SlowFilter(Backend):
        def filter_modes(self, filters):
            try:
                release.wait(2)
                return {}
            finally:
                finished.set()

    slow = SlowFilter("slow")
    later = Backend("later", result=[hit("later", "https://example.org/a")])
    breaker = CircuitBreaker(3, 60)
    try:
        result = run_chain("q", SearchFilters(), 5, ["slow", "later"], {"slow": slow, "later": later}, None,
                           min_engines=1, policy=RetryPolicy(3, 0, 0), breaker=breaker,
                           deadline=time.monotonic() + 0.4)
        assert slow.calls == 0 and later.calls == 1
        assert result.succeeded == ["later"]
        assert result.outcomes[0].kind == "budget_exhausted" and result.outcomes[0].budget_scope == "provider"
        assert result.outcomes[0].attempts == 0 and breaker.state("slow") == "closed"
    finally:
        release.set()
        assert finished.wait(1)


def test_configured_budget_caps_request_and_cache_key(tmp_path):
    backend = Backend("bing", result=[hit("bing", "https://example.org/a")])
    eng = engine(tmp_path, [backend], search_timeout_seconds=0.5)
    one = eng.search("solar", options=SearchOptions(reformulate=False, timeout_seconds=0.2))
    assert one.budget["timeout_seconds"] == 0.2
    second = eng.search("solar", options=SearchOptions(reformulate=False, timeout_seconds=10))
    assert second.budget["timeout_seconds"] == 0.5 and second.cache["status"] == "miss"
    third = eng.search("solar", options=SearchOptions(reformulate=False, timeout_seconds=0.5))
    assert third.cache["status"] == "hit" and backend.calls == 2


def test_deferred_paid_fallback_cannot_exceed_shared_budget(tmp_path):
    release = threading.Event()
    finished = threading.Event()

    class Slow(Backend):
        def search(self, query, filters, limit, context):
            self.calls += 1
            try:
                release.wait(2)
                return []
            finally:
                finished.set()

    slow = Slow("bing")
    paid = Backend("paid-backup", result=[hit("paid-backup", "https://example.org/paid")])
    eng = engine(tmp_path, [slow, paid], search_timeout_seconds=0.2,
                 backup_search_provider="brave", backup_search_api_key="configured")
    try:
        response = eng.search("solar", options=SearchOptions(reformulate=False, cache="bypass"))
        assert slow.calls == 1 and paid.calls == 0
        assert response.no_results_reason == "budget_exhausted" and response.budget["exhausted"]
        assert response.paid_fallback["attempted"] is False
        assert response.outcomes[-1].engine == "paid-backup"
        assert response.outcomes[-1].budget_scope == "search" and response.outcomes[-1].attempts == 0
    finally:
        release.set()
        assert finished.wait(1)


def test_global_deadline_bounds_per_site_gate_without_marking_provider_failed():
    gate = PerSiteConcurrencyGate(limit=1, acquire_timeout=2, limits={"bing": 1})
    breaker = CircuitBreaker(3, 60)
    backend = Backend("bing", result=[hit("bing", "https://example.org/a")])
    with gate.guard("bing"):
        start = time.monotonic()
        result = run_chain("q", SearchFilters(), 5, ["bing"], {"bing": backend}, None,
                           min_engines=1, policy=RetryPolicy(3, 0, 0), breaker=breaker,
                           site_gate=gate, deadline=start + 0.06)
        assert time.monotonic() - start < 0.8
    assert backend.calls == 0
    assert result.outcomes[0].status == "skipped"
    assert result.outcomes[0].kind == "budget_exhausted" and result.outcomes[0].attempts == 0
    assert breaker.state("bing") == "closed"


def test_global_deadline_during_pacing_or_retry_sleep_is_not_retried():
    backend = Backend("bing", result=[hit("bing", "https://example.org/a")])
    pacer = ProviderPacer({"bing": 5}, sleep=lambda _: None)
    pacer.note_retry_after("bing", 5)
    result = run_chain("q", SearchFilters(), 5, ["bing"], {"bing": backend}, None,
                       min_engines=1, policy=RetryPolicy(3, 0, 0), pacer=pacer,
                       deadline=time.monotonic() + 0.5)
    assert backend.calls == 0 and result.outcomes[0].kind == "budget_exhausted"
    assert result.outcomes[0].attempts == 0

    class Failing(Backend):
        def search(self, query, filters, limit, context):
            self.calls += 1
            raise OperationTimeoutError("network timeout", detail="timeout")

    broken = Failing("bing")
    breaker = CircuitBreaker(3, 60)
    result = run_chain("q", SearchFilters(), 5, ["bing"], {"bing": broken}, None,
                       min_engines=1, policy=RetryPolicy(3, 2, 2), breaker=breaker,
                       deadline=time.monotonic() + 0.5)
    assert broken.calls == 1
    assert result.outcomes[0].status == "skipped" and result.outcomes[0].kind == "budget_exhausted"
    assert result.outcomes[0].attempts == 1
    assert breaker.state("bing") == "closed"
    from iralens.search.engine import provider_contributions
    assert provider_contributions(result.outcomes, [])["bing"]["attempts"] == 1
    assert provider_contributions(result.outcomes, [])["bing"]["attempted_queries"] == 1


def test_fast_provider_releases_unused_slice_to_later_provider():
    class Later(Backend):
        def search(self, query, filters, limit, context):
            self.calls += 1
            time.sleep(0.22)
            return [hit(self.name, "https://example.org/a")]

    first = Backend("first")
    later = Later("later")
    result = run_chain("q", SearchFilters(), 5, ["first", "later"], {"first": first, "later": later}, None,
                       min_engines=1, policy=RetryPolicy(1, 0, 0), deadline=time.monotonic() + 0.4)
    assert first.calls == 1 and later.calls == 1
    assert result.outcomes[0].status == "empty" and result.outcomes[1].status == "results"
    assert result.succeeded == ["later"]


def test_parallel_query_forms_share_the_same_global_budget(tmp_path):
    release = threading.Event()
    finished = threading.Event()

    class Slow(Backend):
        def search(self, query, filters, limit, context):
            self.calls += 1
            try:
                release.wait(2)
                return []
            finally:
                finished.set()

    slow = Slow("slow")
    eng = engine(tmp_path, [slow], search_adaptive_queries=False, search_parallel_queries=True,
                 reformulate_max_queries=2)
    start = time.monotonic()
    try:
        response = eng.search("how to fix a cheap car", options=SearchOptions(cache="bypass", timeout_seconds=0.3))
        assert time.monotonic() - start < 0.55
        assert len(response.queries) == 2
        assert response.budget["exhausted"] is True
        assert all(o.kind == "budget_exhausted" and o.budget_scope == "search" for o in response.outcomes)
        assert slow.calls >= 1
    finally:
        release.set()
        assert finished.wait(1)


def test_retry_backoff_respects_provider_slice_then_falls_back():
    failing = Backend("slow", error=OperationTimeoutError("network timeout", detail="timeout"))
    later = Backend("later", result=[hit("later", "https://example.org/a")])
    result = run_chain("q", SearchFilters(), 5, ["slow", "later"], {"slow": failing, "later": later}, None,
                       min_engines=1, policy=RetryPolicy(3, 0.3, 0.3), deadline=time.monotonic() + 0.4)
    assert failing.calls == 1 and later.calls == 1
    assert result.outcomes[0].kind == "budget_exhausted" and result.outcomes[0].budget_scope == "provider"
    assert result.outcomes[0].attempts == 1 and result.outcomes[1].status == "results"


def test_public_search_budget_is_serialized_and_distinct_from_provider_failure(tmp_path):
    release = threading.Event()
    finished = threading.Event()

    class Slow(Backend):
        def search(self, query, filters, limit, context):
            self.calls += 1
            try:
                release.wait(2)
                return []
            finally:
                finished.set()

    slow = Slow("slow")
    eng = engine(tmp_path, [slow])
    try:
        response = eng.search("solar", options=SearchOptions(reformulate=False, cache="bypass", timeout_seconds=0.2))
        assert slow.calls == 1
        assert response.no_results_reason == "budget_exhausted"
        assert response.outcomes[0].kind == "budget_exhausted" and response.outcomes[0].budget_scope == "search"
        assert response.outcomes[0].attempts == 1
        assert response.budget["timeout_seconds"] == 0.2 and response.budget["exhausted"] is True
        assert 0 < response.budget["elapsed_seconds"] < 0.4
        restored = SearchResponse.from_dict(json.loads(json.dumps(response.to_dict())))
        assert restored.budget == response.budget and restored.outcomes[0].budget_scope == "search"
    finally:
        release.set()
        assert finished.wait(1)


def test_global_gate_wait_is_part_of_search_budget(tmp_path):
    backend = Backend("bing", result=[hit("bing", "https://example.org/a")])
    eng = engine(tmp_path, [backend])
    eng.gate = ConcurrencyGate(1, 2)
    with eng.gate:
        start = time.monotonic()
        response = eng.search("solar", options=SearchOptions(reformulate=False, cache="bypass", timeout_seconds=0.1))
        assert time.monotonic() - start < 0.4
    assert backend.calls == 0
    assert response.no_results_reason == "budget_exhausted" and response.budget["exhausted"] is True
    assert response.outcomes[0].budget_scope == "search" and response.outcomes[0].attempts == 0


def test_fractional_provider_timeout_and_validation():
    with search_deadline(time.monotonic() + 0.2, scope="provider"):
        assert 0 < provider_timeout("bing") <= 0.2
    assert provider_timeout("bing", context(search_timeout_seconds=0.3)) == 0.3
    for invalid in (0, -1, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="timeout_seconds"):
            SearchOptions(timeout_seconds=invalid)


def test_quota_counts_physical_attempts_but_not_circuit_skips(tmp_path):
    eng = engine(tmp_path, [Backend("bing")])
    quota = QuotaTracker(tmp_path / "quota")
    eng._quota = quota
    outcomes = [EngineOutcome("brave", "failed", "transient", attempts=2),
                EngineOutcome("brave", "skipped", "budget_exhausted", attempts=1),
                EngineOutcome("brave", "skipped", "circuit_open", attempts=0)]
    diagnostics = eng._mesh_account(outcomes, QueryShape())
    assert diagnostics["brave"]["used"] == 3
    assert quota.stats_view()["brave"]["general"] == {"ok": 0, "fail": 1}
