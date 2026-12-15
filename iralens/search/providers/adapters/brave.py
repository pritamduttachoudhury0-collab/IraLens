# -*- coding: utf-8 -*-
"""Brave Search API free-tier lane (official API, ~2k queries/month).

Site handling is the `site:` / `-site:` / `filetype:` operators in `q`
(emulated under the base taxonomy — a query operator, even though Brave's
index honors it server-side). Locale is native (`country`, `search_lang`);
exact date windows are post-filtered on top of the native `freshness` bucket.
"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any, List, Optional

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text
from ....settings import Settings
from ...engines.base import EMULATED, NATIVE, POST, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://api.search.brave.com/res/v1/web/search"


def _freshness_bucket(date_from: Optional[str]) -> Optional[str]:
    """Map a recent lower bound to Brave's freshness bucket (best effort)."""
    if not date_from:
        return None
    from datetime import date
    try:
        start = date.fromisoformat(date_from[:10])
    except ValueError:
        return None
    try:
        today = date.today()
    except Exception:  # pragma: no cover - wall clock
        return None
    days = (today - start).days
    if days <= 1:
        return "pd"
    if days <= 7:
        return "pw"
    if days <= 31:
        return "pm"
    if days <= 365:
        return "py"
    return None


def parse_web_results(payload: Any, query: str, limit: int,
                      engine: str = "brave") -> List[SearchHit]:
    """Brave response -> SearchHits. Tolerant of shape drift; silent items skipped."""
    if not isinstance(payload, dict):
        return []
    web = payload.get("web")
    items = web.get("results", []) if isinstance(web, dict) else []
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
        published = item.get("age") or item.get("page_age") or ""
        hits.append(SearchHit(
            title=title[:200],
            url=url,
            snippet=str(item.get("description") or "").strip()[:400],
            engine=engine,
            position=len(hits) + 1,
            published_at=str(published)[:10] if published else None,
            query=query,
            raw={k: item[k] for k in ("type", "language", "family_friendly")
                 if k in item},
        ))
        if len(hits) >= limit:
            break
    return hits


class BraveBackend(SearchBackend):
    name = "brave"
    handled = {"include_domains": EMULATED, "exclude_domains": EMULATED,
               "file_type": EMULATED, "date_from": POST, "date_to": POST,
               "language": NATIVE, "region": NATIVE}

    def availability(self):  # type: ignore[override]
        return True, ""

    def build_query(self, query: str, filters: SearchFilters) -> str:
        parts = [query]
        for domain in filters.include_domains:
            parts.append(f"site:{domain}")
        for domain in filters.exclude_domains:
            parts.append(f"-site:{domain}")
        if filters.file_type:
            parts.append(f"filetype:{filters.file_type}")
        return " ".join(parts)

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        settings = Settings.from_config(getattr(context, "config", None))
        key = settings.brave_api_key.strip()
        if not key:
            raise SourceUnavailableError(
                "brave is not configured",
                hint="run `iralens configure providers` and set brave_api_key",
                detail="not_configured",
            )
        params = {"q": query, "count": min(max(1, limit), 20)}
        if offset:
            params["offset"] = str(min(offset, 9))
        if filters.region:
            params["country"] = filters.region.split("-")[0]
        if filters.language:
            params["search_lang"] = filters.language.split("-")[0]
        bucket = _freshness_bucket(filters.date_from)
        if bucket:
            params["freshness"] = bucket
        url = ENDPOINT + "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "application/json", "X-Subscription-Token": key,
                   "User-Agent": "IraLens/0.1"}
        try:
            text = fetch_url_text(url, timeout=15, max_bytes=4 * 1024 * 1024,
                                  headers=headers, same_origin_redirects=True)
            payload = json.loads(text)
        except SourceUnavailableError:
            raise
        except Exception as exc:
            status = getattr(exc, "detail", "") or type(exc).__name__
            raise SourceUnavailableError("brave request failed",
                                         detail=str(status)[:120]) from exc
        if not isinstance(payload, dict) or payload.get("error"):
            raise SourceUnavailableError("brave returned an error",
                                         detail="provider_error")
        return parse_web_results(payload, query, limit)
