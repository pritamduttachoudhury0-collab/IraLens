"""Offline tests for the bounded SQLite/FTS5 candidate index."""

import json
import sqlite3

import pytest

from iralens.cache import ResponseCache
from iralens.errors import SourceUnavailableError
from iralens.reliability import ConcurrencyGate
from iralens.search import SearchEngine
from iralens.search.engines import build_backends
from iralens.search.engines.base import SearchBackend, UNSUPPORTED
from iralens.search.local_index import (
    LocalIndexBackend,
    SQLiteSearchIndex,
    _public_web_url,
    _safe_match_query,
)
from iralens.search.schema import SearchFilters, SearchHit, SearchOptions
from iralens.settings import Settings


def hit(url="https://news.example.org/solar", title="Solar research report",
        snippet="Solar energy research and results.", engine="bing"):
    return SearchHit(title=title, url=url, snippet=snippet, engine=engine,
                     position=1, published_at="2000-03-04")


class OneHitBackend(SearchBackend):
    name = "bing"

    def search(self, query, filters, limit, context, *, offset=0):
        return [hit()]


def test_index_persists_metadata_and_retrieves_matches(tmp_path):
    path = tmp_path / "index.sqlite3"
    index = SQLiteSearchIndex(path)
    assert index.add_hits([hit()]) == 1
    assert index.revision() == 1

    reopened = SQLiteSearchIndex(path)
    results = reopened.search('"solar research"', 5)
    assert len(results) == 1
    assert results[0].engine == "local-index"
    assert results[0].url == "https://news.example.org/solar"
    assert results[0].published_at == "2000-03-04"
    assert results[0].raw["source_engines"] == ["bing"]
    assert "retrieval_mode" in results[0].raw


def test_query_compiler_drops_question_fillers_and_abstains_on_one_term():
    assert _safe_match_query("What should I do to fix it?") == '"fix"'
    expression = _safe_match_query(
        "Python asyncio TaskGroup in Python 3.11 raises ExceptionGroup on cancellation: "
        "what causes it, and how should I handle it?"
    )
    assert "what" not in expression.split(" OR ")
    assert "should" not in expression.split(" OR ")
    assert '"python"' in expression
    assert '"taskgroup"' in expression


def test_local_index_enforces_site_scope_from_reformulated_query(tmp_path):
    index = SQLiteSearchIndex(tmp_path / "index.sqlite3")
    index.add_hits([
        hit("https://docs.python.org/3.11/library/asyncio-task.html",
            "asyncio TaskGroup cancellation", "TaskGroup cancellation and exceptions."),
        hit("https://example.org/python-asyncio",
            "asyncio TaskGroup cancellation", "TaskGroup cancellation and exceptions."),
    ])
    results = index.search("Python asyncio TaskGroup cancellation site:docs.python.org/3.11", 5)
    assert [result.url for result in results] == [
        "https://docs.python.org/3.11/library/asyncio-task.html"
    ]


def test_local_index_does_not_return_topical_neighbor_on_shared_function_word(tmp_path):
    index = SQLiteSearchIndex(tmp_path / "index.sqlite3")
    assert index.add_hits([hit(
        url="https://sourdough.example.org/smell",
        title="What Should Sourdough Starter Smell Like?",
        snippet="A sourdough starter should have a pleasant smell.",
    )]) == 1
    query = (
        "Python asyncio TaskGroup in Python 3.11 raises ExceptionGroup on cancellation: "
        "what causes it, and how should I handle it?"
    )
    assert index.search(query, 5) == []


def test_query_compiler_quotes_terms_and_discards_fts_operators():
    expression = _safe_match_query('solar OR "wind power" -"coal power" NEAR(secret)')
    assert expression
    assert " OR " in expression
    assert "NEAR(" not in expression
    assert "coal" not in expression
    assert all(token.startswith('"') and token.endswith('"')
               for token in expression.split(" OR "))

    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE VIRTUAL TABLE f USING fts5(text)")
        db.execute("INSERT INTO f VALUES ('solar')")
        rows = db.execute("SELECT text FROM f WHERE f MATCH ?", (expression,)).fetchall()
    assert rows == [("solar",)]


def test_private_credentials_and_local_urls_are_not_indexed(tmp_path):
    assert _public_web_url("https://public.example.org/page")
    for url in (
        "file:///etc/passwd", "http://localhost/page", "http://127.0.0.1/",
        "http://10.0.0.1/", "http://192.168.1.2/", "http://printer/",
        "https://user:pass@example.org/private", "http://service.internal/",
        "https://public.example.org/?access_token=secret", "https://public.example.org:99999/",
        "https://public.example.org/" + ("a" * 5000),
    ):
        assert not _public_web_url(url), url

    index = SQLiteSearchIndex(tmp_path / "index.sqlite3")
    bad = [hit(url=url) for url in (
        "http://127.0.0.1/secret", "https://user:pass@example.org/private",
        "http://printer/",
    )]
    assert index.add_hits(bad) == 0
    assert index.search("solar", 10) == []


def test_upsert_merges_sources_and_enforces_document_bound(tmp_path):
    index = SQLiteSearchIndex(tmp_path / "index.sqlite3", max_documents=2)
    index.add_hits([hit("https://a.example.org/one", "Solar one")])
    index.add_hits([hit("https://a.example.org/one?utm_source=search", "Solar one", engine="brave")])
    with sqlite3.connect(index.path) as db:
        row = db.execute("SELECT source_engines FROM documents WHERE url LIKE '%/one%'").fetchone()
    assert row is not None
    assert set(json.loads(row[0])) == {"bing", "brave"}

    index.add_hits([
        hit("https://b.example.org/two", "Solar two"),
        hit("https://c.example.org/three", "Solar three"),
    ])
    with sqlite3.connect(index.path) as db:
        count = db.execute("SELECT count(*) FROM documents").fetchone()[0]
    assert count == 2
    # The oldest observed document was evicted; the two most recently seen remain.
    urls = {result.url for result in index.search("solar", 10)}
    assert "https://a.example.org/one?utm_source=search" not in urls
    assert "https://c.example.org/three" in urls


def test_unavailable_fts5_disables_lane_and_indexing(tmp_path, monkeypatch):
    index = SQLiteSearchIndex(tmp_path / "index.sqlite3")
    monkeypatch.setattr(index, "fts5_available", lambda: False)
    backend = LocalIndexBackend(index=index)
    assert backend.availability() == (False, "SQLite FTS5 is unavailable")
    with pytest.raises(SourceUnavailableError):
        index.add_hits([hit()])
    assert not index.path.exists()


def test_local_backend_uses_post_filters_and_offset(tmp_path):
    index = SQLiteSearchIndex(tmp_path / "index.sqlite3")
    index.add_hits([
        hit("https://a.example.org/one", "Solar one"),
        hit("https://b.example.org/two", "Solar two"),
    ])
    backend = LocalIndexBackend(index=index)
    filters = SearchFilters.build(include_domains=["example.org"], language="en", region="us-en")
    modes = backend.filter_modes(filters)
    assert modes["include_domains"] == "post_filtered"
    assert modes["language"] == UNSUPPORTED
    assert modes["region"] == UNSUPPORTED
    page = backend.search("solar", filters, 1, None, offset=1)
    assert len(page) == 1
    assert page[0].url.startswith("https://")


def test_backend_is_registered_and_search_ingestion_is_best_effort(tmp_path, monkeypatch):
    assert "local-index" in build_backends()
    index = SQLiteSearchIndex(tmp_path / "index.sqlite3")
    local = LocalIndexBackend(index=index)
    engine = SearchEngine(
        Settings(search_engines=("bing",), search_min_engines=1,
                 search_mesh_enabled=False, search_adaptive_queries=False,
                 retry_base_delay_seconds=0, retry_max_delay_seconds=0),
        backends={"bing": OneHitBackend(), "local-index": local},
        cache=ResponseCache(tmp_path / "cache"),
        gate=ConcurrencyGate(2, 1.0),
    )
    default_chain, _readiness = engine.resolve_chain_with_readiness()
    assert default_chain[-1] == "local-index"
    response = engine.search("solar research", options=SearchOptions(
        engines=("bing",), reformulate=False, cache="bypass"))
    assert response.results
    assert index.search("solar research", 5)

    # A runtime without FTS5 must not turn a normal provider result into an error.
    monkeypatch.setattr(index, "fts5_available", lambda: False)
    response = engine.search("solar research", options=SearchOptions(
        engines=("bing",), reformulate=False, cache="bypass"))
    assert response.results


# ---------------------------------------------------------- persistence (T9)
def test_index_memory_persists_across_instances_and_reports_count(tmp_path):
    """The memory layer is one file: a fresh instance on the same path sees
    everything a previous process indexed."""
    path = tmp_path / "memory.sqlite3"
    first = SQLiteSearchIndex(path, max_documents=100)
    assert first.document_count() == 0
    first.add_hits([
        hit("https://a.example.org/one", "Solar one", "Solar energy research one."),
        hit("https://b.example.org/two", "Solar two", "Solar energy research two."),
    ])
    assert first.document_count() == 2

    second = SQLiteSearchIndex(path, max_documents=100)
    assert second.document_count() == 2
    assert {r.url for r in second.search("solar energy research", 10)} == {
        "https://a.example.org/one", "https://b.example.org/two"}


def test_eviction_respects_the_configured_cap_via_document_count(tmp_path):
    index = SQLiteSearchIndex(tmp_path / "index.sqlite3", max_documents=2)
    for i in range(5):
        index.add_hits([hit(f"https://x{i}.example.org/doc{i}", f"Solar doc {i}",
                            f"Solar energy document number {i}.")])
        assert index.document_count() <= 2
    assert index.document_count() == 2


def test_settings_cap_reaches_the_default_backend(tmp_path):
    settings = Settings(search_engines=("bing",), local_index_max_documents=7)
    engine = SearchEngine(settings, cache=ResponseCache(tmp_path / "cache"),
                          gate=ConcurrencyGate(1, 1.0))
    assert engine.backends["local-index"].index.max_documents == 7


def test_settings_cap_must_be_positive():
    with pytest.raises(ValueError, match="local_index_max_documents"):
        Settings(local_index_max_documents=0)
