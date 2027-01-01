# -*- coding: utf-8 -*-
"""GDELT DOC 2.0 public news search API (keyless, intent-routed).

GDELT indexes reporting from a broad set of international news sources and
returns direct publisher URLs. It supplements, rather than replaces, general
web search and is called only for current-event/news-shaped queries. The
`seendate` field is retained as provider provenance; it is an index-seen time,
not a publication date, so it is never used as `published_at`.
"""
from __future__ import annotations

import json
import re
import urllib.parse
from datetime import date
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from ...errors import IraLensError, RateLimitedError, SourceUnavailableError
from ...fetch import fetch_url_text
from ...provider_policy import budget_exhausted, budget_scope, remaining_search_seconds
from ...reliability import HOST_RATE_LIMITER
from ...search.schema import SearchFilters, SearchHit
from .base import NATIVE, POST, SearchBackend

ENDPOINT = "https://api.gdeltproject.org/api/v2/doc/doc"
_HOST = "api.gdeltproject.org"
_MAX_RESPONSE_BYTES = 3 * 1024 * 1024
_USER_AGENT = "IraLens/0.3.5 (https://github.com/pritamduttachoudhury0-collab/IraLens)"
#: The public DOC API's published rate limit is one request every 5 seconds.
#: Pacing faster than this violates the provider's terms and earns a block.
_MIN_INTERVAL_SECONDS = 5.0
#: Below this remaining search budget GDELT is not worth starting: the pacer
#: wait alone can take up to _MIN_INTERVAL_SECONDS and a fetch up to 8s, so a
#: query that reaches GDELT with less than this left should skip it typed
#: (budget_exhausted) instead of compounding into a latency outlier.
_MIN_BUDGET_SECONDS = 6.0
#: Safety margin kept between the fetch timeout and the budget deadline.
_BUDGET_MARGIN_SECONDS = 0.5
#: GDELT signals rate limiting as an HTTP 200 *plain-text* notice (not a 429),
#: e.g. "Please limit requests to one every 5 seconds". Detect it so the chain
#: backs off instead of misreading the notice as malformed JSON.
_RATE_LIMIT_NOTICE = re.compile(
    r"limit\s+requests|one\s+every\s+\d+\s+seconds|too\s+many\s+requests|"
    r"rate\s+limit|please\s+wait|slow\s+down",
    re.IGNORECASE,
)


def _clean(value: Any, limit: int = 500) -> str:
    return " ".join(str(value or "").split())[:limit]


def _seen_date(value: Any) -> Optional[str]:
    """Normalize GDELT's index-seen timestamp without calling it publication."""
    raw = str(value or "").strip()
    match = re.match(r"^(\d{4})(\d{2})(\d{2})T", raw)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3))).isoformat()
    except ValueError:
        return None


def parse_gdelt_payload(payload: Any, query: str, limit: int) -> List[SearchHit]:
    """Parse a GDELT ArtList response into normalized hits, without I/O."""
    articles = payload.get("articles") if isinstance(payload, dict) else None
    if not isinstance(articles, list):
        return []
    hits: List[SearchHit] = []
    for article in articles:
        if len(hits) >= max(0, limit):
            break
        if not isinstance(article, dict):
            continue
        title = _clean(article.get("title"), 240)
        url = _clean(article.get("url"), 2048)
        try:
            parts = urlsplit(url)
            hostname = parts.hostname
        except ValueError:
            continue
        if not title or parts.scheme.lower() not in ("http", "https") or not hostname:
            continue
        domain = _clean(article.get("domain") or parts.hostname, 255).lower()
        language = _clean(article.get("language"), 32)
        source_country = _clean(article.get("sourceCountry"), 32)
        raw: Dict[str, Any] = {"provider": "gdelt", "domain": domain}
        seen = _seen_date(article.get("seendate"))
        if seen:
            raw["seen_at"] = seen
        if language:
            raw["language"] = language
        if source_country:
            raw["source_country"] = source_country
        # GDELT ArtList does not provide a reliable article publication time.
        # Do not turn its index timestamp into fabricated freshness evidence.
        hits.append(SearchHit(
            title=title, url=url, snippet="", engine="gdelt",
            position=len(hits) + 1, published_at=None, query=query, raw=raw,
        ))
    return hits


class GdeltBackend(SearchBackend):
    """Keyless broad news index for queries that ask about current events."""

    name = "gdelt"
    # The public DOC API's pagination contract is not used until it is verified;
    # refusing nonzero offsets is safer than repeating page one as new results.
    paginated = False
    handled = {"date_from": NATIVE, "date_to": NATIVE, "include_domains": POST,
               "exclude_domains": POST, "file_type": POST,
               "language": POST, "region": POST}

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        if offset:
            raise SourceUnavailableError("GDELT does not support verified pagination",
                                         detail="pagination_unsupported")
        settings = getattr(context, "config", None)
        try:
            configured_timeout = max(1, int(settings.get("search_timeout_seconds", 8))) if settings else 8
        except (TypeError, ValueError):
            configured_timeout = 8
        # Keep an unavailable public endpoint from dominating the entire search
        # latency budget; a deployment can still choose a shorter timeout.
        timeout = min(configured_timeout, 8)
        max_records = min(100, max(20, max(1, int(limit)) * 6))
        params: Dict[str, str] = {
            "query": query.strip(),
            "mode": "ArtList",
            "format": "json",
            "maxrecords": str(max_records),
            "sort": "HybridRel",
        }
        if filters.date_from:
            params["startdatetime"] = filters.date_from.replace("-", "") + "000000"
        if filters.date_to:
            params["enddatetime"] = filters.date_to.replace("-", "") + "235959"
        # A news-shaped query with no explicit date window still deserves a
        # recency-bounded search: GDELT's `timespan` limits the index window so
        # a "latest news" question is not answered from years of archive. It is
        # additive and only applied when the caller set no date filter, so the
        # explicit-date contract (startdatetime/enddatetime) is untouched.
        if not filters.date_from and not filters.date_to:
            from ..news import detect_news_intent
            news_intent = detect_news_intent(query)
            if news_intent.is_news:
                days = max(1, min(365, news_intent.effective_window_days()))
                params["timespan"] = f"{days}d"
        url = ENDPOINT + "?" + urllib.parse.urlencode(params)
        # Bound every GDELT spend by the remaining search budget. The pacer
        # wait is the dangerous part: it can block for up to the 5s minimum
        # interval *before* any fetch timeout applies, and with retries that
        # compounded into the measured 198s outlier. Check before waiting,
        # re-check after, and never let the fetch timeout exceed what is left.
        remaining = remaining_search_seconds()
        if remaining is not None and remaining < _MIN_BUDGET_SECONDS:
            raise budget_exhausted(budget_scope())
        HOST_RATE_LIMITER.set_interval(_HOST, _MIN_INTERVAL_SECONDS)
        HOST_RATE_LIMITER.wait(_HOST)
        remaining = remaining_search_seconds()
        if remaining is not None:
            usable = remaining - _BUDGET_MARGIN_SECONDS
            if usable <= 0:
                raise budget_exhausted(budget_scope())
            timeout = min(timeout, usable)
        try:
            text = fetch_url_text(
                url, timeout=timeout, max_bytes=_MAX_RESPONSE_BYTES,
                headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
            )
        except IraLensError:
            raise
        except Exception as exc:
            raise SourceUnavailableError("GDELT news search request failed",
                                         detail=type(exc).__name__) from exc
        # GDELT returns its rate-limit notice as HTTP 200 plain text. Detect it
        # before attempting JSON so the chain sees a rate-limit (wait), not a
        # malformed-response failure.
        stripped = (text or "").strip()
        if stripped and not stripped.startswith(("{", "[")) and _RATE_LIMIT_NOTICE.search(stripped):
            raise RateLimitedError("GDELT rate limit reached", detail="rate_limit_notice",
                                   hint="Wait at least 5 seconds between GDELT requests.")
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise SourceUnavailableError("GDELT returned an invalid response",
                                         detail="invalid_json") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("articles"), list):
            raise SourceUnavailableError("GDELT returned an invalid response",
                                         detail="invalid_json_shape")
        return parse_gdelt_payload(payload, query, max_records)
