# -*- coding: utf-8 -*-
"""Google Programmable Search (free tier, ~100 queries/day).

The quality equalizer: the router RESERVES this lane for hard query-shapes
only (site-restricted, non-English, long-tail) so the tiny daily quota is
never spent on easy queries, and the quota tracker drops it at zero.

Site scoping is native — the ``siteSearch`` parameter restricts the search
to a domain structurally (no operator parsing on Google's side to go wrong).
Multiple include-domains fall back to `site:` operators in ``q``.
"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any, List

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text
from ....settings import Settings
from ...engines.base import NATIVE, POST, SearchBackend
from ...schema import SearchFilters, SearchHit

ENDPOINT = "https://www.googleapis.com/customsearch/v1"


def _date_restrict(filters: SearchFilters) -> str:
    """Google `dateRestrict` (past-N) from the lower bound, best effort."""
    if not filters.date_from:
        return ""
    from datetime import date
    try:
        start = date.fromisoformat(filters.date_from[:10])
        days = (date.today() - start).days
    except ValueError:
        return ""
    except Exception:  # pragma: no cover - wall clock
        return ""
    if days <= 1:
        return "d1"
    if days <= 7:
        return "d7"
    if days <= 31:
        return "m1"
    if days <= 365:
        return "y1"
    return ""


def parse_pse_results(payload: Any, query: str, limit: int,
                      engine: str = "google-pse") -> List[SearchHit]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    hits: List[SearchHit] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        url = str(item.get("link") or "").strip()
        title = str(item.get("title") or "").strip()
        if not url or not title:
            continue
        published = item.get("pagemap", {}).get("metatags", [{}])
        published_at = ""
        if isinstance(published, list) and published and isinstance(published[0], dict):
            published_at = (published[0].get("article:published_time")
                            or published[0].get("og:updated_time") or "")
        hits.append(SearchHit(
            title=title[:200],
            url=url,
            snippet=str(item.get("snippet") or "").strip()[:400],
            engine=engine,
            position=len(hits) + 1,
            published_at=str(published_at)[:10] if published_at else None,
            query=query,
            raw={"displayLink": item.get("displayLink")},
        ))
        if len(hits) >= limit:
            break
    return hits


class GooglePseBackend(SearchBackend):
    name = "google-pse"
    handled = {"include_domains": NATIVE, "exclude_domains": POST,
               "file_type": POST, "date_from": NATIVE, "date_to": POST,
               "language": NATIVE, "region": NATIVE}

    def availability(self):  # type: ignore[override]
        return True, ""

    def build_query(self, query: str, filters: SearchFilters) -> str:
        # siteSearch (single domain, native) is set on the request; multiple
        # domains fall back to operators, exclude/filetype stay operators.
        parts = [query]
        if len(filters.include_domains) > 1:
            scoped = " OR ".join(f"site:{d}" for d in filters.include_domains)
            parts.append(f"({scoped})")
        for domain in filters.exclude_domains:
            parts.append(f"-site:{domain}")
        if filters.file_type:
            parts.append(f"filetype:{filters.file_type}")
        return " ".join(parts)

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        settings = Settings.from_config(getattr(context, "config", None))
        key = settings.google_pse_api_key.strip()
        cx = settings.google_pse_cx.strip()
        if not key or not cx:
            raise SourceUnavailableError(
                "google-pse is not configured",
                hint="run `iralens configure providers` and set google_pse_api_key and google_pse_cx",
                detail="not_configured",
            )
        params = {"key": key, "cx": cx, "q": query,
                  "num": min(max(1, limit), 10)}
        if offset:
            params["start"] = str(offset + 1)
        if len(filters.include_domains) == 1:
            params["siteSearch"] = filters.include_domains[0]
        if filters.language:
            params["lr"] = "lang_" + filters.language.split("-")[0]
        if filters.region:
            params["gl"] = filters.region.split("-")[0]
        restrict = _date_restrict(filters)
        if restrict:
            params["dateRestrict"] = restrict
        url = ENDPOINT + "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "application/json", "User-Agent": "IraLens/0.1"}
        try:
            text = fetch_url_text(url, timeout=15, max_bytes=4 * 1024 * 1024,
                                  headers=headers, same_origin_redirects=True)
            payload = json.loads(text)
        except Exception as exc:
            status = getattr(exc, "detail", "") or type(exc).__name__
            raise SourceUnavailableError("google-pse request failed",
                                         detail=str(status)[:120]) from exc
        if not isinstance(payload, dict):
            raise SourceUnavailableError("google-pse returned an invalid response",
                                         detail="invalid_json_shape")
        if payload.get("error"):
            raise SourceUnavailableError("google-pse returned an error",
                                         detail="provider_error")
        return parse_pse_results(payload, query, limit)
