# -*- coding: utf-8 -*-
"""Marginalia — keyless independent index (not Bing-derived).

The public JSON endpoint is anonymous. Marginalia's index is deliberately
small and indie-web heavy: it contributes true index diversity, not volume.
Domain scoping is post-filtered (its operator support is not a stable API
contract), reported honestly through `handled`.
"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any, List

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text
from ...engines.base import POST, UNSUPPORTED, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://api.marginalia.nu/public/search/"


def parse_marginalia_results(payload: Any, query: str, limit: int,
                             engine: str = "marginalia") -> List[SearchHit]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("results") or payload.get("hits")
    if not isinstance(items, list):
        return []
    hits: List[SearchHit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not url:
            continue
        hits.append(SearchHit(
            title=(title or url)[:200],
            url=url,
            snippet=str(item.get("description") or "").strip()[:400],
            engine=engine,
            position=len(hits) + 1,
            query=query,
            raw={"quality": item.get("quality")},
        ))
        if len(hits) >= limit:
            break
    return hits


class MarginaliaBackend(SearchBackend):
    name = "marginalia"
    handled = {"include_domains": POST, "exclude_domains": POST,
               "date_from": POST, "date_to": POST,
               "language": UNSUPPORTED, "region": UNSUPPORTED}

    def availability(self):  # type: ignore[override]
        return True, ""

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        endpoint = ENDPOINT + urllib.parse.quote(query, safe="") + \
            "?" + urllib.parse.urlencode({"count": min(max(1, limit), 20)})
        try:
            text = fetch_url_text(endpoint, timeout=45, max_bytes=4 * 1024 * 1024,
                                  headers={"Accept": "application/json",
                                           "User-Agent": "IraLens/0.1"},
                                  same_origin_redirects=True)
            payload = json.loads(text)
        except Exception as exc:
            status = getattr(exc, "detail", "") or type(exc).__name__
            raise SourceUnavailableError("marginalia request failed",
                                         detail=str(status)[:120]) from exc
        if not isinstance(payload, dict):
            raise SourceUnavailableError("marginalia returned an invalid response",
                                         detail="invalid_json_shape")
        return parse_marginalia_results(payload, query, limit)
