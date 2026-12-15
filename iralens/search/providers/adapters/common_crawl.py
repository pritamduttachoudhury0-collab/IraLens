# -*- coding: utf-8 -*-
"""Common Crawl index lane — the structural fix for `site:` (C-2).

The CC URL index answers "what does this domain actually contain" from open
data: no bot wall, no SERP parser, no key. Site scoping is NATIVE — the
request asks the index for a domain (`url=…&matchType=domain`), the
restriction is structural, not a query operator.

Honesty: this is a URL index, not a keyword index. It serves site-scoped /
URL-existence shapes only; a keyword query is a typed `SourceUnavailableError`
(= "wrong tool"), never silently empty results. Capture timestamps are crawl
times, never publication dates — they go in `raw`, not `published_at`.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text
from ....settings import Settings
from ...engines.base import NATIVE, POST, SearchBackend
from ...schema import SearchFilters, SearchHit

BASE = "https://index.commoncrawl.org/"
COLLINFO = BASE + "collinfo.json"
#: Used when no index is configured and collinfo cannot be fetched. The
#: adapter reports which index it actually queried in every row's `raw`.
DEFAULT_INDEX = "CC-MAIN-2025-30"


def latest_index_from_collinfo(payload: Any) -> Optional[str]:
    if not isinstance(payload, list) or not payload:
        return None
    first = payload[0]
    if isinstance(first, dict):
        name = first.get("id") or first.get("name")
        return str(name) if name else None
    return None


def parse_index_rows(text: str, limit: int, engine: str = "common-crawl"
                     ) -> List[SearchHit]:
    """JSONL rows {url, timestamp, status, mime, …} -> SearchHits."""
    hits: List[SearchHit] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row: Dict[str, Any] = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        url = str(row.get("url") or "").strip()
        if not url:
            continue
        timestamp = str(row.get("timestamp") or "")
        mime = str(row.get("mime") or row.get("mime-detected") or "")
        captured = f"captured {timestamp[:4] + '-' + timestamp[4:6] + '-' + timestamp[6:8]}" \
            if len(timestamp) >= 8 else "captured"
        hits.append(SearchHit(
            title=url,
            url=url,
            snippet=f"{captured} by the Common Crawl crawl ({mime})".strip(),
            engine=engine,
            position=len(hits) + 1,
            query="",
            # capture time is NOT a publication date — never presented as one
            raw={"timestamp": timestamp, "status": row.get("status"),
                 "mime": mime, "filename": row.get("filename"),
                 "offset": row.get("offset")},
        ))
        if len(hits) >= limit:
            break
    return hits


class CommonCrawlBackend(SearchBackend):
    name = "common-crawl"
    handled = {"include_domains": NATIVE, "exclude_domains": POST,
               "date_from": POST, "date_to": POST,
               "language": POST, "region": POST}

    def availability(self):  # type: ignore[override]
        return True, ""

    def build_query(self, query: str, filters: SearchFilters) -> str:
        # The URL index takes a domain/URL pattern, not keywords. `site:`
        # scope is the query.
        if filters.include_domains:
            return filters.include_domains[0]
        return query.replace("site:", "").split()[0] if "site:" in query.lower() else query

    def _resolve_index(self, settings: Settings) -> str:
        configured = settings.common_crawl_index.strip()
        if configured:
            return configured
        try:
            text = fetch_url_text(COLLINFO, timeout=10, max_bytes=512 * 1024,
                                  headers={"User-Agent": "IraLens/0.1"},
                                  same_origin_redirects=True)
            name = latest_index_from_collinfo(json.loads(text))
            if name:
                return name
        except Exception:
            pass
        return DEFAULT_INDEX

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        settings = Settings.from_config(getattr(context, "config", None))
        domains = list(filters.include_domains)
        if not domains and "site:" in query.lower():
            tail = query.lower().split("site:", 1)[1].split()[0]
            domains = [tail.strip("/")]
        if not domains:
            raise SourceUnavailableError(
                "common-crawl is a URL index and answers site-scoped queries only",
                hint="add include_domains or use a site: query",
                detail="needs_domain_query",
            )
        index = self._resolve_index(settings)
        domain = domains[0]
        params = {
            "url": f"{domain}/*" if not domain.startswith("*") else domain,
            "matchType": "domain",
            "output": "json",
            "limit": str(min(max(1, limit) * 3, 200)),
            "filter": "status:200",
        }
        if offset:
            params["page"] = str(offset)
        import urllib.parse
        url = f"{BASE}{index}-index?" + urllib.parse.urlencode(params)
        try:
            text = fetch_url_text(url, timeout=20, max_bytes=8 * 1024 * 1024,
                                  headers={"User-Agent": "IraLens/0.1"},
                                  same_origin_redirects=True)
        except Exception as exc:
            status = getattr(exc, "detail", "") or type(exc).__name__
            raise SourceUnavailableError("common-crawl index request failed",
                                         detail=str(status)[:120]) from exc
        hits = parse_index_rows(text, limit)
        for hit in hits:
            hit.query = query
            hit.raw["index"] = index
        return hits
