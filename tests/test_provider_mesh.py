# -*- coding: utf-8 -*-
"""Provider mesh (M1): registry, quota-aware router, adapter contracts.

Every adapter contract test runs on a RECORDED FIXTURE (tests/fixtures/providers/)
— the request shape is asserted (site:/date/locale handling, native vs
emulated) and the response parse is asserted against the documented payload
shape. No test touches the network.

Gate evidence kept honest here:
- ``site:`` NATIVE on >= 2 backends (Common Crawl url-index, Google PSE
  siteSearch) — asserted structurally (the request carries the scoping
  parameter), not by operator text.
- zero keys configured => typed `not_configured`, and the engine's Tier-A
  chain is byte-identical (mesh inert).
"""
from __future__ import annotations

import json
import types
from datetime import date, timedelta
from pathlib import Path

import pytest

from iralens.errors import SourceUnavailableError
from iralens.search.providers import (
    GENERAL_INDEXES,
    ProviderSpec,
    QuotaSpec,
    QueryShape,
    QuotaTracker,
    Router,
    build_default_registry,
    is_general_index,
)
from iralens.search.providers.adapters import SPECS, build_mesh_backends
from iralens.search.schema import SearchFilters

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "providers"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _ctx(**settings):
    return types.SimpleNamespace(config=dict(settings) if settings else None)


# ---------------------------------------------------------------- registry
def test_registry_covers_every_mesh_lane() -> None:
    registry = build_default_registry(build_mesh_backends())
    ids = registry.ids()
    for expected in ("duckduckgo", "bing", "mojeek", "searxng", "brave", "tavily",
                     "google-pse", "marginalia", "mwmbl", "stract",
                     "common-crawl", "wayback"):
        assert expected in ids, expected


def test_general_indexes_exclude_verticals_and_url_indexes() -> None:
    registry = build_default_registry(build_mesh_backends())
    general = registry.general_ids()
    assert set(general) == set(GENERAL_INDEXES)
    assert "wikipedia" not in general          # vertical, not redundancy
    assert "common-crawl" not in general       # URL index, not keyword index
    assert not is_general_index("github")
    assert is_general_index("duckduckgo")


def test_only_google_pse_is_reserved() -> None:
    registry = build_default_registry(build_mesh_backends())
    assert registry.reserved_ids() == ["google-pse"]
    pse = registry.spec("google-pse")
    assert pse is not None and pse.quota is not None and pse.quota.n == 100
    assert pse.quota.window == "day"


def test_specs_declare_zero_cost_and_honest_kinds() -> None:
    for spec in SPECS:
        assert spec.cost_per_query == 0.0
        assert spec.kind in ("keyless", "free_tier", "self_hosted", "open_data")
        if spec.kind == "free_tier":
            assert spec.requires_key and spec.quota is not None


# ------------------------------------------------------------------ quota
def test_quota_spend_remaining_and_snapshot(tmp_path: Path) -> None:
    clock = {"t": 1_000_000.0}
    tracker = QuotaTracker(tmp_path / "q.json", now=lambda: clock["t"])
    spec = ProviderSpec(id="brave", kind="free_tier", requires_key=True,
                        quota=QuotaSpec(n=10, window="day"))
    assert tracker.remaining(spec) == 10
    tracker.spend("brave", spec, n=3)
    assert tracker.remaining(spec) == 7
    snap = tracker.snapshot([spec])
    assert snap["brave"] == {"used": 3, "remaining": 7, "window": "day"}


def test_quota_window_resets_after_the_window(tmp_path: Path) -> None:
    clock = {"t": 1_000_000.0}
    tracker = QuotaTracker(tmp_path / "q.json", now=lambda: clock["t"])
    spec = ProviderSpec(id="brave", kind="free_tier", requires_key=True,
                        quota=QuotaSpec(n=10, window="day"))
    tracker.spend("brave", spec, n=10)
    assert tracker.remaining(spec) == 0
    clock["t"] += 86401
    assert tracker.remaining(spec) == 10     # new window


def test_quota_persists_across_instances(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    tracker = QuotaTracker(path)
    spec = ProviderSpec(id="tavily", kind="free_tier", requires_key=True,
                        quota=QuotaSpec(n=5, window="month"))
    tracker.spend("tavily", spec, n=2)
    again = QuotaTracker(path)
    assert again.remaining(spec) == 3


def test_shape_stats_record_success_rate(tmp_path: Path) -> None:
    tracker = QuotaTracker(tmp_path / "q.json")
    shape = QueryShape(site=True)
    tracker.record_outcome("common-crawl", shape, True)
    tracker.record_outcome("common-crawl", shape, True)
    tracker.record_outcome("common-crawl", shape, False)
    assert tracker.success_rate("common-crawl", shape) == pytest.approx(0.6667, abs=1e-3)
    assert tracker.success_rate("common-crawl", QueryShape()) is None


# ------------------------------------------------------------------ router
def _registry_with(*specs: ProviderSpec):
    registry = build_default_registry(build_mesh_backends())
    return registry


def test_router_drops_exhausted_quota_lane(tmp_path: Path) -> None:
    registry = _registry_with()
    tracker = QuotaTracker(tmp_path / "q.json")
    pse = registry.spec("google-pse")
    tracker.spend("google-pse", pse, n=100)
    router = Router(registry, tracker)
    chain = router.order(["duckduckgo", "google-pse"], QueryShape(site=True))
    assert chain == ["duckduckgo"]           # daily guard drops the exhausted lane


def test_router_never_returns_an_empty_chain(tmp_path: Path) -> None:
    registry = _registry_with()
    tracker = QuotaTracker(tmp_path / "q.json")
    for name in ("google-pse",):
        tracker.spend(name, registry.spec(name), n=1000)
    router = Router(registry, tracker)
    chain = router.order(["google-pse"], QueryShape(site=True))
    assert chain == ["google-pse"]           # honest attempt beats a silent no-op


def test_reserved_lane_leads_for_hard_shapes_only(tmp_path: Path) -> None:
    registry = _registry_with()
    router = Router(registry, QuotaTracker(tmp_path / "q.json"))
    hard = router.order(["duckduckgo", "google-pse"], QueryShape(site=True))
    assert hard[0] == "google-pse"
    easy = router.order(["duckduckgo", "google-pse"], QueryShape(words=2))
    assert easy[0] == "duckduckgo"           # easy queries never spend the PSE quota


def test_native_site_lanes_lead_for_site_shapes(tmp_path: Path) -> None:
    registry = _registry_with()
    router = Router(registry, QuotaTracker(tmp_path / "q.json"))
    chain = router.order(
        ["duckduckgo", "mojeek", "common-crawl", "tavily"],
        QueryShape(site=True))
    # native site: handling first (common-crawl url-index, tavily include_domains)
    assert chain.index("common-crawl") < chain.index("duckduckgo")
    assert chain.index("tavily") < chain.index("mojeek")


def test_free_tier_is_conserved_on_easy_queries(tmp_path: Path) -> None:
    registry = _registry_with()
    router = Router(registry, QuotaTracker(tmp_path / "q.json"))
    chain = router.order(["brave", "duckduckgo", "bing"], QueryShape(words=2))
    assert chain.index("brave") > chain.index("duckduckgo")
    assert chain.index("brave") > chain.index("bing")


def test_history_moves_a_provider_up_for_its_shape(tmp_path: Path) -> None:
    registry = _registry_with()
    tracker = QuotaTracker(tmp_path / "q.json")
    shape = QueryShape(words=2)
    for _ in range(5):
        tracker.record_outcome("mojeek", shape, True)
        tracker.record_outcome("duckduckgo", shape, False)
    router = Router(registry, tracker)
    chain = router.order(["duckduckgo", "mojeek"], shape)
    assert chain[0] == "mojeek"


def test_router_disabled_is_passthrough(tmp_path: Path) -> None:
    registry = _registry_with()
    router = Router(registry, QuotaTracker(tmp_path / "q.json"), enabled=False)
    chain = ["duckduckgo", "bing", "mojeek"]
    assert router.order(chain, QueryShape(site=True)) == chain


def test_router_diagnostics_shape(tmp_path: Path) -> None:
    registry = _registry_with()
    tracker = QuotaTracker(tmp_path / "q.json")
    tracker.spend("brave", registry.spec("brave"), n=12)
    router = Router(registry, tracker)
    diag = router.diagnostics()
    assert diag["brave"]["used"] == 12
    assert diag["brave"]["remaining"] == 2000 - 12
    assert diag["duckduckgo"]["remaining"] is None    # unlimited


# ------------------------------------------------------------ adapter I/O
def _capture(monkeypatch, module: str, body: str):
    calls = []

    def fake(url, **kwargs):
        calls.append((url, kwargs))
        return body

    monkeypatch.setattr(f"{module}.fetch_url_text", fake)
    return calls


def test_brave_request_and_parse_on_fixture(monkeypatch) -> None:
    from iralens.search.providers.adapters import brave
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.brave",
                     _fixture("brave_response.json"))
    backend = brave.BraveBackend()
    filters = SearchFilters.build(
        include_domains=("nrel.gov",), language="en", region="us-en",
        date_from=(date.today() - timedelta(days=1)).isoformat())
    hits = backend.search(
        backend.build_query("solar cell efficiency", filters),
        filters, 5, _ctx(brave_api_key="test-key"))
    url, kwargs = calls[0]
    assert "site%3Anrel.gov" in url or "site:nrel.gov" in url
    assert "search_lang=en" in url and "country=us" in url
    assert kwargs["headers"]["X-Subscription-Token"] == "test-key"
    assert [h.url for h in hits] == ["https://www.nrel.gov/pv/cell-efficiency.html",
                                     "https://example.org/solar-efficiency"]
    expected_age = json.loads(_fixture("brave_response.json"))[
        "web"]["results"][0]["page_age"]
    assert hits[0].engine == "brave" and hits[0].published_at == expected_age


def test_tavily_native_include_domains_on_fixture(monkeypatch) -> None:
    from iralens.search.providers.adapters import tavily
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.tavily",
                     _fixture("tavily_response.json"))
    backend = tavily.TavilyBackend()
    filters = SearchFilters.build(include_domains=("nrel.gov",))
    hits = backend.search("solar cell efficiency", filters, 5,
                          _ctx(tavily_api_key="test-key"))
    _url, kwargs = calls[0]
    body = json.loads(kwargs["data"].decode("utf-8"))
    assert body["include_domains"] == ["nrel.gov"]      # native scoping
    assert hits[0].url.endswith("cell-efficiency.html")
    assert hits[0].engine == "tavily"


def test_google_pse_native_sitesearch_on_fixture(monkeypatch) -> None:
    from iralens.search.providers.adapters import google_pse
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.google_pse",
                     _fixture("google_pse_response.json"))
    backend = google_pse.GooglePseBackend()
    filters = SearchFilters.build(
        include_domains=("nrel.gov",), language="de", region="de",
        date_from=(date.today() - timedelta(days=14)).isoformat())
    hits = backend.search("solar cell efficiency", filters, 5,
                          _ctx(google_pse_api_key="test-key",
                               google_pse_cx="cx123"))
    url, _kwargs = calls[0]
    assert "siteSearch=nrel.gov" in url                  # structural, native
    assert "lr=lang_de" in url and "gl=de" in url
    assert "dateRestrict=" in url
    raw_date = json.loads(_fixture("google_pse_response.json"))["items"][0][
        "pagemap"]["metatags"][0]["article:published_time"]
    assert hits[0].published_at == raw_date[:10]
    assert hits[0].engine == "google-pse"


def test_common_crawl_native_site_query_on_fixtures(monkeypatch) -> None:
    from iralens.search.providers.adapters import common_crawl
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.common_crawl",
                     _fixture("common_crawl_rows.jsonl"))
    backend = common_crawl.CommonCrawlBackend()
    filters = SearchFilters.build(include_domains=("nrel.gov",))
    hits = backend.search("site:nrel.gov solar cell efficiency", filters, 5,
                          _ctx(common_crawl_index="CC-MAIN-2026-47"))
    url, _kwargs = calls[0]
    assert "matchType=domain" in url                     # structural, native
    assert "url=nrel.gov" in url or "url=nrel.gov%2F%2A" in url
    assert len(hits) == 3
    assert hits[0].published_at is None                  # capture time ≠ publication
    assert hits[0].raw["timestamp"] == "20261112"


def test_common_crawl_refuses_keyword_only_queries() -> None:
    from iralens.search.providers.adapters import common_crawl
    backend = common_crawl.CommonCrawlBackend()
    with pytest.raises(SourceUnavailableError) as excinfo:
        backend.search("solar cell efficiency", SearchFilters.build(), 5, None)
    assert excinfo.value.detail == "needs_domain_query"


def test_common_crawl_resolves_latest_index_from_collinfo(monkeypatch) -> None:
    from iralens.search.providers.adapters import common_crawl
    bodies = iter([_fixture("common_crawl_collinfo.json"),
                   _fixture("common_crawl_rows.jsonl")])
    calls = []

    def fake(url, **kwargs):
        calls.append(url)
        return next(bodies)

    monkeypatch.setattr("iralens.search.providers.adapters.common_crawl.fetch_url_text", fake)
    hits = common_crawl.CommonCrawlBackend().search(
        "site:nrel.gov", SearchFilters.build(include_domains=("nrel.gov",)), 5, None)
    assert "CC-MAIN-2026-47-index" in calls[1]           # newest from collinfo
    assert hits[0].raw["index"] == "CC-MAIN-2026-47"


def test_independent_indexes_parse_their_shapes(monkeypatch) -> None:
    from iralens.search.providers.adapters import marginalia, mwmbl, stract
    for module, fixture, name in (
            (marginalia, "marginalia_response.json", "marginalia"),
            (mwmbl, "mwmbl_response.json", "mwmbl"),
            (stract, "stract_response.json", "stract")):
        _capture(monkeypatch,
                 f"iralens.search.providers.adapters.{name}", _fixture(fixture))
        hits = module.__dict__[f"{name.capitalize()}Backend"]().search(  # type: ignore[attr-defined]
            "solar cell efficiency", SearchFilters.build(), 5, None)
        assert hits and all(h.engine == name for h in hits), name
        assert all(h.url.startswith("http") for h in hits), name


def test_free_tier_lanes_are_typed_not_configured_without_keys() -> None:
    """Zero keys: never a crash, never a silent empty — a typed refusal."""
    from iralens.search.providers.adapters import brave, google_pse, tavily
    for backend in (brave.BraveBackend(), tavily.TavilyBackend(),
                    google_pse.GooglePseBackend()):
        with pytest.raises(SourceUnavailableError) as excinfo:
            backend.search("q", SearchFilters.build(), 5, _ctx())
        assert excinfo.value.detail == "not_configured"


def test_native_site_on_at_least_two_backends() -> None:
    """The M1 gate clause, asserted structurally on declared + tested modes."""
    from iralens.search.providers.adapters import common_crawl, google_pse
    native = [backend for backend in (common_crawl.CommonCrawlBackend(),
                                      google_pse.GooglePseBackend())
              if backend.filter_modes(SearchFilters.build(
                  include_domains=("example.org",)))["include_domains"] == "native"]
    assert len(native) >= 2


def test_mwmbl_parses_real_captured_shape() -> None:
    """Mwmbl: top-level JSON array, title/extract as highlight segments."""
    from iralens.search.providers.adapters import mwmbl
    payload = json.loads(_fixture("mwmbl_response.json"))
    assert isinstance(payload, list)              # captured shape, 2026-12-15
    hits = mwmbl.parse_mwmbl_results(payload, "solar cell efficiency", 5)
    assert hits[0].title == "Solar cell efficiency boosted by bio-material"
    assert hits[0].url == "https://optics.org/news/10/10/40"
    assert hits[1].title == "cell efficiency Archives - PV Tech"
    assert "City University" in hits[1].snippet   # segments joined


def test_stract_parses_source_verified_shape(monkeypatch) -> None:
    """Stract: /beta/api/search, camelCase body, webpages[].snippet fragments."""
    from iralens.search.providers.adapters import stract
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.stract",
                     _fixture("stract_response.json"))
    backend = stract.StractBackend()
    hits = backend.search("solar cell efficiency", SearchFilters.build(), 5, None)
    url, kwargs = calls[0]
    assert url.endswith("/beta/api/search")       # /api/search 308-redirects
    body = json.loads(kwargs["data"].decode("utf-8"))
    assert "numResults" in body and "flattenResponse" in body
    assert hits[0].title == "Solar cell efficiency explained"
    assert hits[0].snippet.startswith("A review of single-junction")
    assert "and the practical records behind them." in hits[0].snippet
    assert hits[1].engine == "stract"


# --- P5: Common Crawl Parquet path, CDX fallback, circuit reporting ----------

def test_common_crawl_without_duckdb_falls_back_to_cdx_and_records_choice(monkeypatch) -> None:
    import sys
    from iralens.search.providers.adapters import common_crawl

    monkeypatch.setitem(sys.modules, "duckdb", None)  # optional extra absent
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.common_crawl",
                     _fixture("common_crawl_rows.jsonl"))
    backend = common_crawl.CommonCrawlBackend()
    hits = backend.search("site:nrel.gov solar",
                          SearchFilters.build(include_domains=("nrel.gov",)), 5,
                          _ctx(common_crawl_index="CC-MAIN-2026-47"))
    assert hits
    assert calls and "matchType=domain" in calls[0][0]     # CDX path used
    assert all(h.raw.get("cc_path") == "cdx_no_duckdb" for h in hits)


class _StubDuckdbConn:
    def __init__(self, rows):
        self._rows = rows
        self.sql = ""
        self.params = None
        self.closed = False

    def execute(self, sql, params=None):
        self.sql = sql
        self.params = params
        return self

    def fetchall(self):
        return list(self._rows)

    def close(self):
        self.closed = True


def _stub_duckdb(monkeypatch, rows):
    import sys
    import types as _types

    conn = _StubDuckdbConn(rows)
    module = _types.ModuleType("duckdb")
    module.connect = lambda *a, **k: conn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "duckdb", module)
    return conn


def test_common_crawl_parquet_path_with_stubbed_duckdb(monkeypatch) -> None:
    from iralens.search.providers.adapters import common_crawl

    rows = [
        ("https://www.nrel.gov/pv/cell-efficiency.html", "20261112",
         "crawl-data/CC-MAIN-2026-47/segments/abc/warc/xyz.warc.gz", "1234",
         "18422", "text/html", "200"),
        ("https://www.nrel.gov/gone.html", "20261112",
         "crawl-data/CC-MAIN-2026-47/segments/abc/warc/xyz.warc.gz", "9999",
         "10", "text/html", "404"),
    ]
    conn = _stub_duckdb(monkeypatch, rows)
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.common_crawl",
                     _fixture("common_crawl_rows.jsonl"))
    backend = common_crawl.CommonCrawlBackend()
    hits = backend.search("site:nrel.gov solar",
                          SearchFilters.build(include_domains=("nrel.gov",)), 5,
                          _ctx(common_crawl_index="CC-MAIN-2026-47"))
    assert "s3://commoncrawl/cc-index/table/cc-main/warc/" in conn.sql
    assert calls == []                                     # no CDX HTTP at all
    assert [h.url for h in hits] == ["https://www.nrel.gov/pv/cell-efficiency.html"]
    assert hits[0].published_at is None                    # capture time ≠ publication
    assert hits[0].raw["cc_path"] == "parquet"
    assert hits[0].raw["index"] == "CC-MAIN-2026-47"
    assert hits[0].raw["mime"] == "text/html"
    assert hits[0].raw["filename"].endswith("xyz.warc.gz")


def test_common_crawl_single_url_routes_to_cdx(monkeypatch) -> None:
    from iralens.search.providers.adapters import common_crawl

    conn = _stub_duckdb(monkeypatch, [
        ("https://www.nrel.gov/should-not-be-used.html", "20261112", "f.warc.gz",
         "1", "2", "text/html", "200")])
    calls = _capture(monkeypatch, "iralens.search.providers.adapters.common_crawl",
                     _fixture("common_crawl_rows.jsonl"))
    backend = common_crawl.CommonCrawlBackend()
    hits = backend.search("site:nrel.gov/pv/cell-efficiency.html",
                          SearchFilters.build(), 5,
                          _ctx(common_crawl_index="CC-MAIN-2026-47"))
    assert conn.sql == ""                                  # Parquet never queried
    assert calls and "matchType=domain" in calls[0][0]
    assert hits and all(h.raw.get("cc_path") == "cdx" for h in hits)


def test_common_crawl_open_circuit_zero_success_is_unavailable(tmp_path, monkeypatch) -> None:
    """P5.4: a lane open with zero successes reads `unavailable` in doctor."""
    from iralens.reliability import PersistentCircuitBreaker
    from iralens.sources.search import _engine_circuits

    state = tmp_path / "search-health.sqlite3"
    breaker = PersistentCircuitBreaker(2, 60, state_path=state)
    breaker.record_failure("common-crawl", kind="unavailable")
    breaker.record_failure("common-crawl", kind="unavailable")
    monkeypatch.setattr("iralens.config.state_dir", lambda: tmp_path)
    circuits = _engine_circuits()
    cc = circuits["common-crawl"]
    assert cc["state"] == "open"
    assert cc["total_successes"] == 0
    assert cc["availability"] == "unavailable"


# --- P6: throughput via fan-out breadth (politeness invariants unchanged) -----

_ENGINE_HOSTS = {
    "bing": "www.bing.com",
    "mwmbl": "api.mwmbl.org",
    "mojeek": "www.mojeek.com",
    "marginalia": "api2.marginalia-search.com",
    "wikipedia": "en.wikipedia.org",
    "semantic-search": "mcporter-bridge",
}


def test_default_chain_widens_fanout_to_distinct_hosts() -> None:
    """P6.1: mojeek + marginalia join the default chain — more distinct
    upstream hosts means more parallel capacity without hammering one."""
    from iralens.search import SearchEngine
    from iralens.search.engines import build_backends
    from iralens.settings import Settings

    settings = Settings()
    assert "mojeek" in settings.search_engines
    assert "marginalia" in settings.search_engines
    engine = SearchEngine(settings, backends=build_backends())
    chain, _readiness = engine.resolve_chain_with_readiness()
    assert {"mojeek", "marginalia"} <= set(chain)
    new_hosts = {_ENGINE_HOSTS[name] for name in chain if name in _ENGINE_HOSTS}
    old_hosts = {_ENGINE_HOSTS[n] for n in ("bing", "mwmbl", "wikipedia")}
    assert len(new_hosts) > len(old_hosts)
    assert len(new_hosts) >= 5


def test_per_host_politeness_invariants_unchanged() -> None:
    """P6.3: breadth, not hammering — intervals/concurrency/per-site caps hold."""
    from iralens.provider_policy import (
        DEFAULT_PROVIDER_CONCURRENCY,
        DEFAULT_PROVIDER_INTERVALS,
    )
    from iralens.settings import Settings

    assert DEFAULT_PROVIDER_INTERVALS["bing"] == 0.5
    assert DEFAULT_PROVIDER_INTERVALS["mojeek"] == 2.0
    assert DEFAULT_PROVIDER_INTERVALS["marginalia"] == 2.0
    assert DEFAULT_PROVIDER_INTERVALS["mwmbl"] == 1.0
    assert DEFAULT_PROVIDER_CONCURRENCY["bing"] == 2
    assert DEFAULT_PROVIDER_CONCURRENCY["mojeek"] == 1
    assert DEFAULT_PROVIDER_CONCURRENCY["marginalia"] == 1
    assert Settings().search_per_site_concurrent == 3


def test_cache_ttl_not_raised_without_measurement() -> None:
    """P6.2: 300 -> 900 was 'consider, but measure first'. Offline there is
    no measurement, and a longer TTL trades against news freshness, so the
    TTL stays 300 until a live measurement justifies changing it."""
    from iralens.settings import Settings

    assert Settings().cache_search_ttl_seconds == 300
