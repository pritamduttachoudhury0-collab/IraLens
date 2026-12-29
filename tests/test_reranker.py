# -*- coding: utf-8 -*-
"""Local cross-encoder reranker (T8): opt-in, stub-scored, graceful absence.

No model is downloaded in these tests: the scorer is an injected stub. The
contracts pinned here are the ones that matter — disabled means
byte-identical ranking, enabled means the stub's scores blend into the
combined score and reorder, absence means skipped-and-recorded, never an
error out of a search.
"""

from __future__ import annotations

import pytest

from iralens.cache import ResponseCache
from iralens.reliability import ConcurrencyGate
from iralens.search import SearchEngine
from iralens.search.engines.base import SearchBackend
from iralens.search.reranker import RerankerUnavailable, rerank
from iralens.search.schema import SearchHit, SearchOptions
from iralens.settings import Settings


def _hit(title, url, snippet=""):
    return SearchHit(title=title, url=url, snippet=snippet, engine="bing", position=1)


class TableBackend(SearchBackend):
    name = "bing"

    def __init__(self, rows):
        self.rows = rows

    def search(self, query, filters, limit, context, *, offset=0):
        return [SearchHit(title=t, url=u, snippet=s, engine=self.name,
                          position=i + 1, query=query)
                for i, (t, u, s) in enumerate(self.rows)]


ROWS = [
    ("Solar panel efficiency news", "https://a.example.org/news",
     "solar panel efficiency general roundup"),
    ("Solar panel efficiency record", "https://b.example.org/record",
     "solar panel efficiency record certified laboratory result"),
]


def _engine(tmp_path, *, enabled=False, scorer=None, **settings_kw):
    settings = Settings(search_engines=("bing",), search_min_engines=1,
                        search_mesh_enabled=False, search_adaptive_queries=False,
                        search_rerank_enabled=enabled, **settings_kw)
    return SearchEngine(settings, backends={"bing": TableBackend(ROWS)},
                        cache=ResponseCache(tmp_path / "cache"),
                        gate=ConcurrencyGate(2, 1.0), reranker_scorer=scorer)


def _search(engine, query="solar panel efficiency"):
    return engine.search(query, options=SearchOptions(cache="bypass",
                                                      reformulate=False))


def _record_scores(scorer, seen):
    def stub(query, texts):
        seen.append(list(texts))
        return scorer(query, texts)
    return stub


# ---------------------------------------------------------------- pure rerank
def test_rerank_follows_stub_scores_and_respects_top_n():
    hits = [_hit(f"doc {i}", f"https://example.org/{i}") for i in range(5)]
    seen = []

    def scorer(query, texts):
        seen.append(list(texts))
        return [1.0 if "doc 1" in t else 0.5 if "doc 0" in t else 0.9
                for t in texts]

    out = rerank("q", hits, top_n=2, scorer=scorer)
    # Only the top-2 were scored; the tail kept its order untouched.
    assert len(seen[0]) == 2
    assert [h.title for h in out] == ["doc 1", "doc 0", "doc 2", "doc 3", "doc 4"]


def test_rerank_trivial_inputs_are_noops():
    assert rerank("q", [], scorer=lambda q, t: []) == []
    one = [_hit("only", "https://example.org/1")]
    assert rerank("q", one, scorer=lambda q, t: [1.0]) == one
    assert rerank("q", one * 2, top_n=0, scorer=lambda q, t: [1.0]) == one * 2


def test_rerank_missing_library_raises_typed_unavailable(monkeypatch):
    from iralens.search import reranker as reranker_mod

    def boom(model):
        raise RerankerUnavailable("sentence-transformers is not installed (ImportError)")

    monkeypatch.setattr(reranker_mod, "_load_scorer", boom)
    with pytest.raises(RerankerUnavailable, match="not installed"):
        rerank("q", [_hit("a", "https://a.example.org/1"),
                     _hit("b", "https://b.example.org/2")])


# -------------------------------------------------------------------- engine
def test_rerank_disabled_is_byte_identical(tmp_path):
    """With the stage off, an injected scorer must change nothing at all."""
    with_stub = _engine(tmp_path / "a", scorer=lambda q, texts: [0.0] * len(texts))
    without = _engine(tmp_path / "b")
    r1 = _search(with_stub)
    r2 = _search(without)
    shape = lambda rs: [(r.url, r.score, r.score_breakdown) for r in rs]  # noqa: E731
    assert shape(r1.results) == shape(r2.results)
    assert all("rerank" not in r.score_breakdown for r in r1.results)
    assert r1.to_dict()["degradation"].get("rerank", {}) in ({}, None)


def test_rerank_enabled_blends_stub_scores_and_reorders(tmp_path):
    base = _search(_engine(tmp_path / "base"))
    base_order = [r.url for r in base.results]
    assert len(base_order) == 2

    def scorer(query, texts):
        return [1.0 if "record" in t else 0.0 for t in texts]

    eng = _engine(tmp_path / "on", enabled=True, scorer=scorer,
                  search_rerank_weight=1.0)
    resp = _search(eng)
    assert [r.url for r in resp.results] == list(reversed(base_order))
    top = resp.results[0]
    assert top.score_breakdown["rerank"] == 1.0
    # The lexical factors are preserved alongside the rerank signal.
    assert {"relevance", "authority", "freshness", "agreement"} <= set(top.score_breakdown)
    info = resp.to_dict()["degradation"]["rerank"]
    assert info["applied"] is True
    assert info["reranked"] == 2
    assert resp.filters["report"]["rerank"]["applied"] is True


def test_rerank_unavailable_skips_and_records(tmp_path, monkeypatch):
    from iralens.search import reranker as reranker_mod

    def boom(model):
        raise RerankerUnavailable("sentence-transformers is not installed (ImportError)")

    monkeypatch.setattr(reranker_mod, "_load_scorer", boom)
    base = _search(_engine(tmp_path / "base2"))
    eng = _engine(tmp_path / "on2", enabled=True)   # scorer=None -> loader path
    resp = _search(eng)
    assert [r.url for r in resp.results] == [r.url for r in base.results]
    assert all("rerank" not in r.score_breakdown for r in resp.results)
    info = resp.to_dict()["degradation"]["rerank"]
    assert info["applied"] is False
    assert "not installed" in info["reason"]
    assert "reranker unavailable" in resp.summary
    assert "ranking unchanged" in resp.summary


def test_rerank_settings_defaults_off():
    settings = Settings()
    assert settings.search_rerank_enabled is False
    assert settings.search_rerank_model == "BAAI/bge-reranker-v2-m3"
    assert settings.search_rerank_top_n == 50
    with pytest.raises(ValueError, match="search_rerank_top_n"):
        Settings(search_rerank_top_n=0)
