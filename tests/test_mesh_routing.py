# -*- coding: utf-8 -*-
"""Provider-mesh routing inside SearchEngine (M1 integration).

Tier-A invariant: with ZERO keys configured and an ordinary query the engine
chain is byte-identical to the pre-mesh behavior and nothing is written to
quota state. The mesh engages when it is actually in play — a keyed free tier
or a site-shape — and then reports quota spend in response diagnostics.
"""
from __future__ import annotations

from pathlib import Path

from iralens.cache import ResponseCache
from iralens.reliability import ConcurrencyGate
from iralens.search import SearchEngine
from iralens.search.engines.base import SearchBackend
from iralens.search.providers import QuotaTracker
from iralens.search.schema import EngineOutcome, SearchFilters, SearchHit, SearchOptions
from iralens.settings import Settings


class FakeBackend(SearchBackend):
    def __init__(self, name, hits=None):
        self.name = name
        self.calls = 0
        self._hits = hits or [("T", "https://example.org/x")]

    def search(self, query, filters, limit, context, *, offset=0):
        self.calls += 1
        return [SearchHit(title=t, url=u, snippet="s", engine=self.name,
                          position=i + 1, query=query)
                for i, (t, u) in enumerate(self._hits)]


def _engine(tmp_path, *, settings_kw=None):
    from iralens.search.providers.adapters import build_mesh_backends
    fakes = {n: FakeBackend(n) for n in ("duckduckgo", "bing", "mojeek")}
    backends = {**fakes, **build_mesh_backends()}
    settings = Settings(search_engines=("duckduckgo", "bing", "mojeek"),
                        search_min_engines=1,
                        retry_base_delay_seconds=0.0,
                        search_adaptive_queries=False,
                        **(settings_kw or {}))
    quota = QuotaTracker(tmp_path / "quota.json")
    return SearchEngine(settings, backends=backends,
                        cache=ResponseCache(tmp_path / "c"),
                        gate=ConcurrencyGate(2, 1.0),
                        quota=quota), quota


def test_zero_keys_plain_query_chain_is_untouched(tmp_path: Path) -> None:
    eng, quota = _engine(tmp_path)
    chain, shape, active = eng._route_mesh(
        ["duckduckgo", "bing", "mojeek"], "solar cell efficiency",
        SearchFilters.build(), {})
    assert active is False
    assert chain == ["duckduckgo", "bing", "mojeek"]
    assert not (tmp_path / "quota.json").exists()      # Tier-A writes nothing


def test_zero_keys_plain_search_reports_no_provider_diagnostics(tmp_path: Path) -> None:
    eng, _quota = _engine(tmp_path)
    resp = eng.search("solar cell efficiency",
                      options=SearchOptions(reformulate=False, cache="bypass"))
    assert resp.providers == {}


def test_site_shape_inserts_common_crawl_and_leads(tmp_path: Path) -> None:
    eng, _quota = _engine(tmp_path)
    chain, shape, active = eng._route_mesh(
        ["duckduckgo", "bing", "mojeek"], "site:nrel.gov solar cell efficiency",
        SearchFilters.build(include_domains=("nrel.gov",)), {})
    assert active is True
    assert shape.site is True
    assert "common-crawl" in chain
    assert chain[0] == "common-crawl"        # native site: leads (C-2)


def test_keyed_brave_joins_and_diagnostics_show_spend(tmp_path: Path) -> None:
    eng, quota = _engine(tmp_path, settings_kw={"brave_api_key": "test-key"})
    chain, shape, active = eng._route_mesh(
        ["duckduckgo", "bing", "mojeek"], "solar cell efficiency",
        SearchFilters.build(), {})
    assert active is True
    assert "brave" in chain
    outcomes = [EngineOutcome(engine="brave", status="results", kind="ok", count=3),
                EngineOutcome(engine="duckduckgo", status="results", kind="ok", count=3)]
    diag = eng._mesh_account(outcomes, shape)
    assert diag["brave"]["used"] == 1 and diag["brave"]["remaining"] == 1999
    assert diag["duckduckgo"]["remaining"] is None     # unlimited lane: no budget


def test_reserved_pse_only_for_hard_shapes(tmp_path: Path) -> None:
    eng, _quota = _engine(tmp_path, settings_kw={
        "google_pse_api_key": "test-key", "google_pse_cx": "cx1"})
    easy_chain, _, active = eng._route_mesh(
        ["duckduckgo", "bing"], "capital of france", SearchFilters.build(), {})
    assert "google-pse" not in easy_chain and active is False
    hard_chain, shape, active = eng._route_mesh(
        ["duckduckgo", "bing"], "site:nrel.gov solar cell efficiency",
        SearchFilters.build(include_domains=("nrel.gov",)), {})
    assert active is True and shape.hard is True
    assert hard_chain[0] == "google-pse"     # reserved lane leads hard shapes


def test_exhausted_daily_pse_quota_is_not_spent(tmp_path: Path) -> None:
    eng, quota = _engine(tmp_path, settings_kw={
        "google_pse_api_key": "test-key", "google_pse_cx": "cx1"})
    quota.spend("google-pse", eng._mesh_handles()[0].spec("google-pse"), n=100)
    chain, _shape, _active = eng._route_mesh(
        ["duckduckgo", "bing"], "site:nrel.gov solar cell efficiency",
        SearchFilters.build(include_domains=("nrel.gov",)), {})
    assert "google-pse" not in chain          # daily guard: dropped at zero
    assert "common-crawl" in chain


def test_mesh_disabled_is_fully_inert(tmp_path: Path) -> None:
    eng, _quota = _engine(tmp_path, settings_kw={
        "search_mesh_enabled": False, "brave_api_key": "test-key"})
    chain, shape, active = eng._route_mesh(
        ["duckduckgo", "bing"], "site:nrel.gov x",
        SearchFilters.build(include_domains=("nrel.gov",)), {})
    # routing hook still runs, but the settings gate in _run keeps the chain
    assert isinstance(chain, list)
    resp = eng.search("site:nrel.gov x",
                      options=SearchOptions(reformulate=False, cache="bypass",
                                            engines=["duckduckgo", "bing"]))
    assert resp.providers == {}


def test_providers_status_masks_keys_and_shows_quota(tmp_path) -> None:
    import os
    os.environ["IRALENS_HOME"] = str(tmp_path)
    try:
        from iralens import IraLens
        hil = IraLens()
        hil.configure("brave_api_key", "super-secret")
        status = hil.providers_status()
        assert status["set_keys"]["brave_api_key"] is True
        assert "super-secret" not in __import__("json").dumps(status)
        assert status["quota"]["brave"]["remaining"] == 2000
        by_id = {p["id"]: p for p in status["providers"]}
        assert by_id["brave"]["configured"] is True
        assert by_id["tavily"]["configured"] is False
    finally:
        os.environ.pop("IRALENS_HOME", None)


def test_cli_configure_providers_lists_status(tmp_path) -> None:
    import os
    os.environ["IRALENS_HOME"] = str(tmp_path)
    try:
        from iralens import cli
        code = cli.main(["configure", "providers", "--json"])
        assert code == 0
    finally:
        os.environ.pop("IRALENS_HOME", None)
