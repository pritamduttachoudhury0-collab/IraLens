# -*- coding: utf-8 -*-
"""Mwmbl — keyless, community-curated open search index.

Independent index diversity (not Bing-derived). Domain scoping is
post-filtered; the API surface is deliberately minimal.
"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any, List

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text
from ...engines.base import POST, UNSUPPORTED, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://api.mwmbl.org/search/"


def parse_mwmbl_results(payload: Any, query: str, limit: int,
                        engine: str = "mwmbl") -> List[SearchHit]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("results") or payload.get("hits")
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
            snippet=str(item.get("extract") or item.get("description") or "").strip()[:400],
            engine=engine,
            position=len(hits) + 1,
            query=query,
        ))
        if len(hits) >= limit:
            break
    return hits


class MwmblBackend(SearchBackend):
    name = "mwmbl"
    handled = {"include_domains": POST, "exclude_domains": POST,
               "date_from": POST, "date_to": POST,
               "language": UNSUPPORTED, "region": UNSUPPORTED}

    def availability(self):  # type: ignore[override]
        return True, ""

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        endpoint = ENDPOINT + "?" + urllib.parse.urlencode(
            {"s": query, "n": min(max(1, limit), 20)})
        try:
            text = fetch_url_text(endpoint, timeout=15, max_bytes=4 * 1024 * 1024,
                                  headers={"Accept": "application/json",
                                           "User-Agent": "IraLens/0.1"},
                                  same_origin_redirects=True)
            payload = json.loads(text)
        except Exception as exc:
            status = getattr(exc, "detail", "") or type(exc).__name__
            raise SourceUnavailableError("mwmbl request failed",
                                         detail=str(status)[:120]) from exc
        if not isinstance(payload, dict):
            raise SourceUnavailableError("mwmbl returned an invalid response",
                                         detail="invalid_json_shape")
        return parse_mwmbl_results(payload, query, limit)
