# -*- coding: utf-8 -*-
"""Tavily free-tier lane (official API, ~1k queries/month).

Answer-oriented results plus content snippets for the research lane. Domain
scoping is native (``include_domains`` / ``exclude_domains`` are API
arguments). No locale parameters — locale filters are honestly unsupported.
"""
from __future__ import annotations

import json
from typing import Any, List

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text
from ....settings import Settings
from ...engines.base import NATIVE, POST, UNSUPPORTED, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://api.tavily.com/search"


def parse_tavily_results(payload: Any, query: str, limit: int,
                         engine: str = "tavily") -> List[SearchHit]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("results")
    if not isinstance(items, list):
        return []
    hits: List[SearchHit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        if not url or not title:
            continue
        hits.append(SearchHit(
            title=title[:200],
            url=url,
            snippet=str(item.get("content") or "").strip()[:400],
            engine=engine,
            position=len(hits) + 1,
            query=query,
            raw={"score": item.get("score")},
        ))
        if len(hits) >= limit:
            break
    return hits


class TavilyBackend(SearchBackend):
    name = "tavily"
    handled = {"include_domains": NATIVE, "exclude_domains": NATIVE,
               "date_from": POST, "date_to": POST,
               "language": UNSUPPORTED, "region": UNSUPPORTED}

    def availability(self):  # type: ignore[override]
        return True, ""

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        settings = Settings.from_config(getattr(context, "config", None))
        key = settings.tavily_api_key.strip()
        if not key:
            raise SourceUnavailableError(
                "tavily is not configured",
                hint="run `iralens configure providers` and set tavily_api_key",
                detail="not_configured",
            )
        body: dict = {"query": query, "max_results": min(max(1, limit), 20),
                      "search_depth": "basic", "include_answer": False,
                      "include_raw_content": False}
        if filters.include_domains:
            body["include_domains"] = list(filters.include_domains)
        if filters.exclude_domains:
            body["exclude_domains"] = list(filters.exclude_domains)
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {key}", "User-Agent": "IraLens/0.1"}
        try:
            text = fetch_url_text(ENDPOINT, timeout=15, max_bytes=4 * 1024 * 1024,
                                  headers=headers,
                                  data=json.dumps(body).encode("utf-8"),
                                  same_origin_redirects=True)
            payload = json.loads(text)
        except Exception as exc:
            status = getattr(exc, "detail", "") or type(exc).__name__
            raise SourceUnavailableError("tavily request failed",
                                         detail=str(status)[:120]) from exc
        if not isinstance(payload, dict) or payload.get("error"):
            raise SourceUnavailableError("tavily returned an error",
                                         detail="provider_error")
        return parse_tavily_results(payload, query, limit)
