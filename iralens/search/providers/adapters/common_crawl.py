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
#: Common Crawl's columnar (Parquet) URL index over the public, unauthenticated
#: S3 bucket. DuckDB reads it with predicate pushdown, so a domain sweep does
#: not hammer the heavily rate-limited CDX API. Live reachability of this exact
#: layout is [LIVE-ONLY] (see remaining_path.md P5); any failure falls back to
#: CDX and records that choice on every hit.
PARQUET_BASE = "s3://commoncrawl/cc-index/table/cc-main/warc/"
PARQUET_GLOB = PARQUET_BASE + "**/*.parquet"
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


def _is_single_url(domain: str) -> bool:
    """True for one concrete URL (a path whose last segment names a file).

    Route by shape: bare domains and `*` prefix patterns are sweeps (Parquet);
    a specific URL is a single lookup (CDX, where it is appropriate).
    """
    text = (domain or "").strip()
    low = text.lower()
    for scheme in ("https://", "http://"):
        if low.startswith(scheme):
            text = text[len(scheme):]
            break
    text = text.strip("/")
    if not text or "*" in text or "/" not in text:
        return False
    return "." in text.rsplit("/", 1)[-1]


def _row_value(row: Any, key: str, index: int) -> Any:
    if isinstance(row, dict):
        return row.get(key)
    if isinstance(row, (list, tuple)) and len(row) > index:
        return row[index]
    return None


def parse_parquet_rows(rows: Any, limit: int, query: str = "", index: str = ""
                       ) -> List[SearchHit]:
    """DuckDB rows (url, timestamp, filename, offset, length, mime, status)
    -> SearchHits with Parquet provenance. Capture time is never a
    publication date; non-200 rows are dropped, never presented as found."""
    hits: List[SearchHit] = []
    for row in rows or []:
        status = _row_value(row, "status", 6)
        if status not in (None, "", "200", 200):
            continue
        url = str(_row_value(row, "url", 0) or "").strip()
        if not url:
            continue
        timestamp = str(_row_value(row, "timestamp", 1) or "")
        mime = str(_row_value(row, "mime", 5) or "")
        captured = f"captured {timestamp[:4] + '-' + timestamp[4:6] + '-' + timestamp[6:8]}" \
            if len(timestamp) >= 8 else "captured"
        hits.append(SearchHit(
            title=url, url=url,
            snippet=f"{captured} by the Common Crawl crawl ({mime})".strip(),
            engine="common-crawl", position=len(hits) + 1, query=query,
            raw={"cc_path": "parquet", "index": index, "timestamp": timestamp,
                 "status": status, "mime": mime,
                 "filename": _row_value(row, "filename", 2),
                 "offset": _row_value(row, "offset", 3),
                 "length": _row_value(row, "length", 4)},
        ))
        if len(hits) >= max(1, limit):
            break
    return hits


def _like_pattern(domain: str) -> str:
    text = (domain or "").strip()
    low = text.lower()
    for scheme in ("https://", "http://"):
        if low.startswith(scheme):
            text = text[len(scheme):]
            break
    core = text.strip("/").rstrip("*").rstrip("/").replace("%", "")
    return f"%{core}/%"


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

    def _parquet_search(self, domain: str, query: str, limit: int, offset: int,
                        index_name: str):
        """Domain/prefix sweep over the Parquet index via DuckDB (optional).

        Returns (hits, "") on success — possibly an honest empty list — or
        (None, reason) when DuckDB is absent/unusable so the caller falls
        back to CDX and records the choice.
        """
        try:
            import duckdb
        except ImportError:
            return None, "duckdb_absent"
        conn = None
        try:
            conn = duckdb.connect(":memory:")
            try:
                conn.execute("INSTALL httpfs")
                conn.execute("LOAD httpfs")
            except Exception:
                pass  # an offline/bundled httpfs may already be present
            sql = ("SELECT url, timestamp, filename, offset, length, mime, status "
                   f"FROM read_parquet('{PARQUET_GLOB}') "
                   "WHERE url LIKE ? LIMIT ? OFFSET ?")
            rows = conn.execute(
                sql, [_like_pattern(domain), int(min(max(1, limit) * 3, 200)),
                      int(max(0, offset))]).fetchall()
        except Exception:
            return None, "parquet_failed"
        finally:
            if conn is not None:
                close = getattr(conn, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        return parse_parquet_rows(rows, limit, query=query, index=index_name), ""

    def _cdx_search(self, domain: str, query: str, limit: int, offset: int,
                    settings: Settings) -> List[SearchHit]:
        index = self._resolve_index(settings)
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
        domain = domains[0]
        # Route by shape: domain/prefix sweeps go to the Parquet columnar
        # index (no CDX rate limit); a single concrete URL goes to CDX.
        # Without the duckdb extra (or if the Parquet read fails) the lane
        # degrades to CDX-only and records that choice on every hit.
        if not _is_single_url(domain):
            index_name = settings.common_crawl_index.strip() or DEFAULT_INDEX
            hits, reason = self._parquet_search(domain, query, limit, offset, index_name)
            if hits is not None:
                return hits
            fallback = "cdx_no_duckdb" if reason == "duckdb_absent" else "cdx_parquet_failed"
            hits = self._cdx_search(domain, query, limit, offset, settings)
            for hit in hits:
                hit.raw["cc_path"] = fallback
            return hits
        hits = self._cdx_search(domain, query, limit, offset, settings)
        for hit in hits:
            hit.raw["cc_path"] = "cdx"
        return hits
