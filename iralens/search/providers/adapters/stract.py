# -*- coding: utf-8 -*-
"""Stract — keyless independent search index.

Another non-Bing-derived index for true diversity. The service is small and
may be unavailable; when it is, the typed failure opens its circuit and the
mesh moves on — the mesh never depends on any one independent index.
"""
from __future__ import annotations

import json
from typing import Any, List

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text
from ...engines.base import POST, UNSUPPORTED, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://stract.com/api/search"


def parse_stract_results(payload: Any, query: str, limit: int,
                         engine: str = "stract") -> List[SearchHit]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("web_results") or payload.get("results")
    if not isinstance(items, list):
        return []
    hits: List[SearchHit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("link") or "").strip()
        title = str(item.get("title") or "").strip()
        if not url:
            continue
        hits.append(SearchHit(
            title=(title or url)[:200],
            url=url,
            snippet=str(item.get("snippet") or item.get("description") or "").strip()[:400],
            engine=engine,
            position=len(hits) + 1,
            query=query,
        ))
        if len(hits) >= limit:
            break
    return hits


class StractBackend(SearchBackend):
    name = "stract"
    handled = {"include_domains": POST, "exclude_domains": POST,
               "date_from": POST, "date_to": POST,
               "language": UNSUPPORTED, "region": UNSUPPORTED}

    def availability(self):  # type: ignore[override]
        return True, ""

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        import json as _json
        body = _json.dumps({"query": query,
                            "num_results": min(max(1, limit), 20)}).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json", "User-Agent": "IraLens/0.1"}
        try:
            text = fetch_url_text(ENDPOINT, timeout=15, max_bytes=4 * 1024 * 1024,
                                  headers=headers, data=body,
                                  same_origin_redirects=True)
            payload = json.loads(text)
        except Exception as exc:
            status = getattr(exc, "detail", "") or type(exc).__name__
            raise SourceUnavailableError("stract request failed",
                                         detail=str(status)[:120]) from exc
        if not isinstance(payload, dict):
            raise SourceUnavailableError("stract returned an invalid response",
                                         detail="invalid_json_shape")
        return parse_stract_results(payload, query, limit)
