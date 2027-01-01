"""P3: filetype: must work natively where engines support it.

Regression: filetype:pdf returned zero results because enforcement was a
URL-suffix post-filter only, dropping real PDFs served at suffix-less URLs
such as arXiv's /pdf/1706.03762.
"""
from __future__ import annotations

from iralens.cache import ResponseCache
from iralens.reliability import ConcurrencyGate
from iralens.search import SearchEngine
from iralens.search.engines.base import EMULATED, POST, SearchBackend
from iralens.search.engines.bing import BingBackend
from iralens.search.engines.mojeek import MojeekBackend
from iralens.search.queryplan import compile_query
from iralens.search.schema import SearchFilters, SearchHit, SearchOptions
from iralens.settings import Settings


def _engine(tmp_path, backends, **overrides):
    settings = Settings(retry_base_delay_seconds=0.0, retry_max_delay_seconds=0.0,
                        search_min_engines=1, search_mesh_enabled=False, **overrides)
    return SearchEngine(settings, backends={b.name: b for b in backends},
                        cache=ResponseCache(tmp_path / "cache"),
                        gate=ConcurrencyGate(2, 1.0))


class _StubBackend(SearchBackend):
    """Fake backend with a configurable file_type mode and canned hits."""

    def __init__(self, name, hits, *, file_type_mode=None):
        self.name = name
        self._hits = hits
        self.handled = {}
        if file_type_mode is not None:
            self.handled["file_type"] = file_type_mode

    def search(self, query, filters, limit, context):
        return [SearchHit(title=t, url=u, snippet=s, engine=self.name,
                          position=i + 1, query=query, raw=dict(raw or {}))
                for i, (t, u, s, raw) in enumerate(self._hits)]


def test_bing_appends_filetype_to_upstream_query():
    built = BingBackend().build_query("python asyncio tutorial",
                                      SearchFilters.build(file_type="pdf"))
    assert built == "python asyncio tutorial filetype:pdf"


def test_mojeek_appends_filetype_to_upstream_query():
    built = MojeekBackend().build_query("python asyncio tutorial",
                                        SearchFilters.build(file_type="pdf"))
    assert "filetype:pdf" in built


def test_native_bing_result_without_pdf_suffix_survives(tmp_path, monkeypatch):
    import iralens.search.engines.bing as bing_mod

    html = """<html><body><ol id="b_results">
      <li class="b_algo"><h2><a href="https://arxiv.org/pdf/1706.03762">Attention Is All You Need</a></h2>
      <div class="b_caption"><p>Transformer paper.</p></div></li>
      </ol></body></html>"""
    monkeypatch.setattr(bing_mod, "fetch_serp_html", lambda ctx, url, timeout: html)
    engine = _engine(tmp_path, [BingBackend()], search_engines=("bing",))
    resp = engine.search("attention is all you need",
                         filters=SearchFilters.build(file_type="pdf"),
                         options=SearchOptions(reformulate=False, cache="bypass"))
    assert [r.url for r in resp.results] == ["https://arxiv.org/pdf/1706.03762"]
    mechanism = resp.filters["report"]["file_type_mechanism"]
    assert mechanism.get("native", 0) >= 1
    verification = resp.filters["query_plan"]["verification"]["results"][0]
    assert verification["constraints"]["file_type"]["status"] == "PASS"


def test_reported_content_type_is_preferred_over_suffix(tmp_path):
    backend = _StubBackend("stub", [
        ("Paper", "https://arxiv.org/pdf/1706.03762", "A paper.", {"mime": "application/pdf"}),
        ("Page", "https://example.org/page", "Not a pdf.", {"mime": "text/html"}),
    ], file_type_mode=POST)
    engine = _engine(tmp_path, [backend], search_engines=("stub",))
    resp = engine.search("paper", filters=SearchFilters.build(file_type="pdf"),
                         options=SearchOptions(reformulate=False, cache="bypass"))
    assert [r.url for r in resp.results] == ["https://arxiv.org/pdf/1706.03762"]
    assert resp.filters["report"]["file_type_mechanism"].get("content_type", 0) == 1


def test_post_only_engine_still_enforces_suffix(tmp_path):
    backend = _StubBackend("stub", [
        ("Paper", "https://example.org/paper.pdf", "pdf.", None),
        ("Page", "https://example.org/other", "html.", None),
    ], file_type_mode=POST)
    engine = _engine(tmp_path, [backend], search_engines=("stub",))
    resp = engine.search("paper", filters=SearchFilters.build(file_type="pdf"),
                         options=SearchOptions(reformulate=False, cache="bypass"))
    assert [r.url for r in resp.results] == ["https://example.org/paper.pdf"]
    assert resp.filters["report"]["file_type_mechanism"].get("url_suffix", 0) == 1


def test_no_engine_supports_filetype_reports_operator_unsupported(tmp_path):
    backend = _StubBackend("stub", [
        ("Page", "https://example.org/page", "html only.", None),
    ])  # file_type not in handled -> UNSUPPORTED
    engine = _engine(tmp_path, [backend], search_engines=("stub",))
    resp = engine.search("paper", filters=SearchFilters.build(file_type="pdf"),
                         options=SearchOptions(reformulate=False, cache="bypass"))
    assert resp.results == []
    assert resp.no_results_reason == "operator_unsupported"


def test_verify_result_accepts_content_type_and_native_evidence():
    plan = compile_query("filetype:pdf attention")
    by_mime = plan.verify_result({
        "url": "https://arxiv.org/pdf/1706.03762", "title": "t", "snippet": "s",
        "raw": {"mime": "application/pdf"},
    })
    assert by_mime["constraints"]["file_type"]["status"] == "PASS"
    by_native = plan.verify_result({
        "url": "https://arxiv.org/pdf/1706.03762", "title": "t", "snippet": "s",
        "file_type_evidence": "native:bing",
    })
    assert by_native["constraints"]["file_type"]["status"] == "PASS"
    bare = plan.verify_result({
        "url": "https://arxiv.org/pdf/1706.03762", "title": "t", "snippet": "s",
    })
    assert bare["constraints"]["file_type"]["status"] == "FAIL"
