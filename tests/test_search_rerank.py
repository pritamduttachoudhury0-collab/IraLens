"""P8: opt-in cross-encoder reranker — offline stub contracts.

The real model (sentence-transformers) is never loaded here: its weights are
not reachable from this sandbox, so precision/latency are [LIVE-ONLY] and are
recorded as unmeasured in BENCHMARKS.md. What is pinned offline is the seam:
disabled by default, blended when a scorer is available, and an honest
typed status (never a silent no-op) when enabled but unavailable.
"""
from __future__ import annotations

import pytest

from iralens.cache import ResponseCache
from iralens.reliability import ConcurrencyGate
from iralens.search import SearchEngine
from iralens.search.engines.base import SearchBackend
from iralens.search.schema import SearchHit, SearchOptions
from iralens.settings import Settings


class _FakeBackend(SearchBackend):
    name = "fake"
    handled = {}

    def search(self, query, filters, limit, context):
        rows = [
            ("Solar panel efficiency", "https://example.org/generic",
             "Solar panel efficiency overview portal"),
            ("Study", "https://example.org/specific", "specific measurements"),
        ]
        return [SearchHit(title=t, url=u, snippet=s, engine=self.name,
                          position=i + 1, query=query)
                for i, (t, u, s) in enumerate(rows)]


def _engine(tmp_path, **kw):
    values = dict(search_engines=("fake",), search_min_engines=1,
                  retry_base_delay_seconds=0.0, retry_max_delay_seconds=0.0,
                  search_mesh_enabled=False)
    values.update(kw)
    return SearchEngine(Settings(**values), backends={"fake": _FakeBackend()},
                        cache=ResponseCache(tmp_path / "c"),
                        gate=ConcurrencyGate(2, 1.0))


def _search(engine):
    return engine.search("solar panel efficiency",
                         options=SearchOptions(reformulate=False, cache="bypass"))


class _FakeModel:
    """Scores the text containing 'specific' far above the generic one."""

    def predict(self, pairs):
        return [10.0 if "specific" in text else -10.0 for _q, text in pairs]


def test_rerank_disabled_by_default_keeps_existing_order(tmp_path):
    assert Settings().search_rerank_enabled is False
    assert Settings().search_rerank_weight == 0.25
    resp = _search(_engine(tmp_path))
    assert resp.results[0].url == "https://example.org/generic"
    assert "rerank" not in resp.filters["report"]


def test_rerank_blends_stub_scores_and_reports_status(tmp_path, monkeypatch):
    import iralens.search.rerank as rerank_mod

    monkeypatch.setattr(rerank_mod, "_load_model", lambda name: _FakeModel())
    engine = _engine(tmp_path, search_rerank_enabled=True, search_rerank_weight=1.0)
    resp = _search(engine)
    assert resp.results[0].url == "https://example.org/specific"
    assert resp.results[0].score_breakdown["rerank"] > resp.results[1].score_breakdown["rerank"]
    status = resp.filters["report"]["rerank"]
    assert status["applied"] is True
    assert status["candidates"] == 2


def test_rerank_unavailable_model_keeps_order_and_says_so(tmp_path, monkeypatch):
    import iralens.search.rerank as rerank_mod

    def boom(name):
        raise RuntimeError("weights unreachable")

    monkeypatch.setattr(rerank_mod, "_load_model", boom)
    engine = _engine(tmp_path, search_rerank_enabled=True)
    resp = _search(engine)
    assert resp.results[0].url == "https://example.org/generic"
    status = resp.filters["report"]["rerank"]
    assert status["applied"] is False
    assert "unavailable" in status["reason"]


def test_rerank_missing_extra_is_typed_not_silent(monkeypatch):
    import sys
    import iralens.search.rerank as rerank_mod

    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    rerank_mod._MODEL_CACHE.pop(rerank_mod.DEFAULT_MODEL, None)
    scores, reason = rerank_mod.rerank_scores("q", ["text"])
    assert scores is None
    assert "unavailable" in reason
