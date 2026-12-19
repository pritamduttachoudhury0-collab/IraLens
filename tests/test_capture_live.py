# -*- coding: utf-8 -*-
"""capture_live.py is offline-testable: sanitization, manifest, refusal capture."""
from __future__ import annotations

import json
import types
from pathlib import Path

from benchmarks import capture_live
from iralens.search.providers.adapters import brave, common_crawl
from iralens.search.schema import SearchFilters


def test_sanitize_strips_secrets_everywhere() -> None:
    url = "https://api.example.com/search?key=super-secret&q=x&cx=abc"
    assert "super-secret" not in capture_live.sanitize(url)
    assert "key=***" in capture_live.sanitize(url)
    headers = {"X-Subscription-Token": "t0p", "Accept": "application/json",
               "Authorization": "Bearer t0p"}
    clean = capture_live.sanitize_headers(headers)
    assert clean["X-Subscription-Token"] == "***"
    assert clean["Authorization"] == "***"
    assert clean["Accept"] == "application/json"


def test_capture_lane_records_raw_response_and_hits(monkeypatch,
                                                    tmp_path: Path) -> None:
    body = json.dumps({"web": {"results": [
        {"title": "T", "url": "https://example.org/a", "description": "d"}]}})
    monkeypatch.setattr("iralens.search.providers.adapters.brave.fetch_url_text",
                        lambda url, **kw: body)
    backend = brave.BraveBackend()
    payload = capture_live._capture_lane(
        "brave", backend, "q", SearchFilters.build(),
        types.SimpleNamespace(config={"brave_api_key": "super-secret"}))
    assert payload["ok"] is True
    assert payload["response"] == body
    assert payload["hits"] == [{"title": "T", "url": "https://example.org/a"}]
    assert "super-secret" not in json.dumps(payload)   # key never captured
    path = capture_live.write_capture(tmp_path, payload)
    assert path.is_file()
    manifest = capture_live.write_manifest(tmp_path, [
        {"file": path.relative_to(tmp_path).as_posix(), "lane": "brave",
         "sha256": "x", "ok": True, "captured_at": "now"}])
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert data["captures"][0]["lane"] == "brave"


def test_capture_lane_records_html_transport_for_public_engines(monkeypatch) -> None:
    from iralens.search.engines import bing

    html = '<div id="b_results"><li class="b_algo"><h2><a href="https://example.org/a">Solar</a></h2></li></div>'
    monkeypatch.setattr(bing, "fetch_serp_html", lambda context, url, timeout: html)
    payload = capture_live._capture_lane("bing", bing.BingBackend(), "solar", SearchFilters(), None)
    assert payload["ok"] is True and payload["response"] == html
    assert payload["request"]["url"].startswith("https://www.bing.com/search?")
    assert payload["hits"] == [{"title": "Solar", "url": "https://example.org/a"}]


def test_capture_lane_captures_refusals_honestly(monkeypatch) -> None:
    from iralens.errors import SourceUnavailableError

    def refuse(url, **kw):
        raise SourceUnavailableError("blocked", detail="captcha")

    monkeypatch.setattr("iralens.search.providers.adapters.common_crawl.fetch_url_text",
                        refuse)
    payload = capture_live._capture_lane(
        "common-crawl", common_crawl.CommonCrawlBackend(), "site:example.com",
        SearchFilters.build(include_domains=("example.com",)), None)
    assert payload["ok"] is False
    assert payload["reason"] == "source_unavailable"
    assert payload["detail"] == "captcha"
