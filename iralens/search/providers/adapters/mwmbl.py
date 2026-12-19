# -*- coding: utf-8 -*-
"""Mwmbl — keyless, community-curated open search index.

Uses the documented v1 endpoint with a compatibility alias for deployments
that still expose the old `/search/` route. The v1 list and v2 object formats
are both parsed; malformed non-empty responses are never silent empties.
"""
from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any, List

from ....errors import ExtractionError, IraLensError, OperationTimeoutError, SourceUnavailableError
from ....fetch import fetch_url_text
from ....provider_policy import provider_timeout
from ...engines.base import POST, UNSUPPORTED, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://api.mwmbl.org/api/v1/search/"
LEGACY_ENDPOINT = "https://api.mwmbl.org/search/"


def _flatten(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(str(seg.get("value", "")) for seg in value
                       if isinstance(seg, dict) and isinstance(seg.get("value"), str))
    return ""


def parse_mwmbl_results(payload: Any, query: str, limit: int,
                        engine: str = "mwmbl", *, strict: bool = False) -> List[SearchHit]:
    items: Any
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get("results") if "results" in payload else payload.get("hits")
    else:
        items = None
    if not isinstance(items, list):
        if strict:
            raise ExtractionError("mwmbl response layout changed", detail="layout_changed:missing_results")
        return []
    hits: List[SearchHit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or item.get("link") or "").strip()
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.netloc:
            continue
        title = _flatten(item.get("title")).strip()
        snippet = _flatten(item.get("extract") or item.get("description") or item.get("content"))
        raw = {k: item[k] for k in ("source", "engine", "score") if k in item}
        hits.append(SearchHit(
            title=(title or url)[:200], url=url, snippet=snippet.strip()[:400],
            engine=engine, position=len(hits) + 1, query=query, raw=raw,
        ))
        if len(hits) >= limit:
            break
    if strict and items and not hits:
        raise ExtractionError("mwmbl result item layout changed", detail="layout_changed:invalid_items")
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
        if offset:
            raise SourceUnavailableError("mwmbl does not support pagination", detail="pagination_unsupported")
        timeout = provider_timeout(self.name, context)
        deadline = time.monotonic() + timeout
        for index, base in enumerate((ENDPOINT, LEGACY_ENDPOINT)):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OperationTimeoutError("mwmbl search deadline exceeded", detail="timeout")
            params = {"s": query}
            if index == 1:
                params["n"] = str(min(max(1, limit), 20))  # legacy alias historically supported this
            try:
                text = fetch_url_text(base + "?" + urllib.parse.urlencode(params), timeout=max(0.001, remaining),
                                      deadline_seconds=max(0.001, remaining), max_bytes=4 * 1024 * 1024,
                                      headers={"Accept": "application/json", "User-Agent": "IraLens/0.1"},
                                      same_origin_redirects=True)
            except IraLensError as exc:
                if index == 0 and getattr(exc, "detail", "") in ("http_404", "http_405"):
                    continue
                raise
            except Exception as exc:
                raise SourceUnavailableError("mwmbl request failed", detail=type(exc).__name__) from exc
            try:
                payload = json.loads(text)
            except (json.JSONDecodeError, TypeError) as exc:
                if index == 0:
                    continue
                raise ExtractionError("mwmbl returned non-JSON", detail="layout_changed:invalid_json") from exc
            if isinstance(payload, dict) and payload.get("error"):
                raise SourceUnavailableError("mwmbl reported a provider error", detail="provider_error")
            try:
                return parse_mwmbl_results(payload, query, limit, strict=True)
            except ExtractionError:
                if index == 0:
                    continue
                raise
        raise SourceUnavailableError("mwmbl request failed", detail="no_endpoint")
