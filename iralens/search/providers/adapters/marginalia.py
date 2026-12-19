# -*- coding: utf-8 -*-
"""Marginalia — keyless independent index (not Bing-derived).

The provider documents the literal `public` key for experimentation. It is
shared and often rate-limited; it is not an operator-supplied credential. The
old api.marginalia.nu endpoint was deprecated and timed out in the canary;
this adapter uses the documented v2 host and a bounded timeout instead.
"""
from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any, Dict, List

from ....errors import ExtractionError, IraLensError, OperationTimeoutError, SourceUnavailableError
from ....fetch import fetch_url_text
from ....provider_policy import provider_timeout
from ...engines.base import POST, UNSUPPORTED, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://api2.marginalia-search.com/search"
API_PATH_ENDPOINT = "https://api2.marginalia-search.com/api/v2/search"
PUBLIC_KEY = "public"  # published by Marginalia; not a user secret


def parse_marginalia_results(payload: Any, query: str, limit: int,
                             engine: str = "marginalia", *, strict: bool = False) -> List[SearchHit]:
    if not isinstance(payload, dict):
        if strict:
            raise ExtractionError("marginalia response layout changed", detail="layout_changed:invalid_json_shape")
        return []
    items = payload.get("results") if "results" in payload else payload.get("hits")
    if not isinstance(items, list):
        if strict:
            raise ExtractionError("marginalia response layout changed", detail="layout_changed:missing_results")
        return []
    hits: List[SearchHit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "").strip()
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        if parts.scheme not in ("http", "https") or not parts.netloc:
            continue
        description = item.get("description") or item.get("snippet") or ""
        hits.append(SearchHit(
            title=(title or url)[:200], url=url,
            snippet=(description if isinstance(description, str) else "").strip()[:400],
            engine=engine, position=len(hits) + 1, query=query,
            raw={k: item[k] for k in ("quality", "format", "details") if k in item},
        ))
        if len(hits) >= limit:
            break
    if strict and items and not hits:
        raise ExtractionError("marginalia result item layout changed", detail="layout_changed:invalid_items")
    return hits


class MarginaliaBackend(SearchBackend):
    name = "marginalia"
    paginated = True
    handled = {"include_domains": POST, "exclude_domains": POST,
               "date_from": POST, "date_to": POST,
               "language": UNSUPPORTED, "region": UNSUPPORTED}

    def availability(self):  # type: ignore[override]
        return True, ""

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        limit = min(max(1, limit), 100)
        page_size = limit
        page = 1 + max(0, offset) // page_size
        skip = max(0, offset) % page_size
        timeout = provider_timeout(self.name, context)
        deadline = time.monotonic() + timeout
        hits: List[SearchHit] = []
        while len(hits) < limit:
            params: Dict[str, Any] = {"query": query, "count": page_size}
            if page > 1:
                params["page"] = page
            for index, base in enumerate((ENDPOINT, API_PATH_ENDPOINT)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise OperationTimeoutError("marginalia search deadline exceeded", detail="timeout")
                endpoint = base + "?" + urllib.parse.urlencode(params)
                try:
                    text = fetch_url_text(endpoint, timeout=max(0.001, remaining),
                                          deadline_seconds=max(0.001, remaining), max_bytes=4 * 1024 * 1024,
                                          headers={"Accept": "application/json", "API-Key": PUBLIC_KEY,
                                                   "User-Agent": "IraLens/0.1"},
                                          same_origin_redirects=True)
                    break
                except IraLensError as exc:
                    if index == 0 and getattr(exc, "detail", "") in ("http_404", "http_405"):
                        continue
                    raise
                except Exception as exc:
                    raise SourceUnavailableError("marginalia request failed", detail=type(exc).__name__) from exc
            else:  # pragma: no cover - loop always breaks or raises
                raise SourceUnavailableError("marginalia request failed", detail="no_endpoint")
            try:
                payload = json.loads(text)
            except (json.JSONDecodeError, TypeError) as exc:
                raise ExtractionError("marginalia returned non-JSON", detail="layout_changed:invalid_json") from exc
            page_hits = parse_marginalia_results(payload, query, page_size, strict=True)
            hits.extend(page_hits[skip:])
            if len(page_hits) < page_size:
                break
            skip = 0
            page += 1
        for position, hit in enumerate(hits[:limit], 1):
            hit.position = position
        return hits[:limit]
