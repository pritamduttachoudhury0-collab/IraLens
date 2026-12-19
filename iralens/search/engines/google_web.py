# -*- coding: utf-8 -*-
"""Optional Google public HTML search, no API key.

This is a separate index from Bing/Brave, but public Google often challenges
shared networks. It is registered for explicit selection, not a default or a
claim of availability. The keyed Google PSE lane remains separate.
"""
from __future__ import annotations

import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ...errors import ExtractionError, SourceUnavailableError
from ...provider_policy import provider_timeout
from ...reliability import classify_block
from ...search.schema import SearchFilters, SearchHit
from .base import EMULATED, NATIVE, POST, SearchBackend, fetch_serp_html
from .html_tree import Node, ResultTreeParser

ENDPOINT = "https://www.google.com/search"


@dataclass
class ParsedPage:
    hits: List[Dict[str, str]] = field(default_factory=list)
    block: Optional[str] = None
    looks_like_serp: bool = False
    empty: bool = False


def decode_google_url(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    try:
        parts = urllib.parse.urlsplit(href)
    except ValueError:
        return href
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.path == "/url" and (not host or host == "google.com" or host.endswith(".google.com")):
        target = urllib.parse.parse_qs(parts.query).get("q", [""])[0]
        if target.startswith(("http://", "https://")):
            return target
    return href


def _external(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return False
        host = (parts.hostname or "").lower().rstrip(".")
        return not ((host == "google.com" or host.endswith(".google.com"))
                    and parts.path.startswith(("/search", "/url", "/sorry")))
    except ValueError:
        return False


def _select(tag: str, attrs: Dict[str, str]) -> bool:
    classes = set((attrs.get("class") or "").lower().split())
    if attrs.get("data-text-ad") or attrs.get("data-ad"):
        return False
    return tag in ("div", "li", "article") and bool(classes & {"g", "zmzfab", "mjjyud", "gx5zad"})


def _from_root(root: Node) -> Optional[Dict[str, str]]:
    title = url = ""
    for node in root.walk():
        if node.tag != "a":
            continue
        href = decode_google_url(node.attrs.get("href") or "")
        if not _external(href):
            continue
        headings = [n for n in node.walk() if n.tag in ("h2", "h3") or "cva68e" in n.classes()]
        if headings:
            title, url = headings[0].text(), href
            if title:
                break
        if "fulhoc" in node.classes() and node.text():
            title, url = node.text(), href
            break
    if not url or not title:
        return None
    snippet = ""
    for node in root.walk():
        if node.classes() & {"vwic3b", "fyystc", "iszvec"} and node.text():
            snippet = node.text()
            break
    if not snippet:
        for node in root.walk():
            if node.tag == "p" and node.text():
                snippet = node.text()
                break
    return {"url": url, "title": title, "snippet": snippet}


def parse_results_page(html: str) -> ParsedPage:
    parser = ResultTreeParser(_select)
    parser.feed(html or "")
    parser.close()
    parser.finish()
    hits = [hit for root in parser.roots if (hit := _from_root(root)) is not None]
    unique: Dict[str, Dict[str, str]] = {}
    for hit in hits:
        unique.setdefault(hit["url"], hit)
    hits = list(unique.values())
    low = (html or "").lower()
    empty = not hits and any(marker in low for marker in ("did not match any documents", "no results found",
                                                          "your search did not match"))
    looks = bool(parser.roots) or any(marker in low for marker in ('id="search"', 'id="rcnt"',
                                       "zmzfab", "fulhoc", "cva68e", "mjjyud"))
    block = None
    if not hits and not empty:
        block = classify_block(html or "")
        if not block and ("/sorry/" in low or "google.com/sorry" in low):
            block = "captcha"
    return ParsedPage(hits=hits, looks_like_serp=looks, empty=empty, block=block)


class GoogleWebBackend(SearchBackend):
    name = "google-web"
    paginated = True
    handled = {"include_domains": EMULATED, "exclude_domains": EMULATED,
               "file_type": EMULATED, "date_from": POST, "date_to": POST,
               "language": NATIVE, "region": NATIVE}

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
        params: Dict[str, Any] = {"q": query}
        if offset:
            params["start"] = offset
        if filters.language:
            params["hl"] = filters.language
        if filters.region:
            parts = filters.region.split("-")
            language_codes = {"en", "hi", "as", "bn", "fr", "de", "es", "pt", "ja", "zh", "ar", "ru"}
            country = (parts[-1] if len(parts) > 1 and len(parts[-1]) == 2
                       and (parts[-1].isupper() or parts[0].lower() in language_codes) else parts[0])
            if len(country) == 2:
                params["gl"] = country.lower()
        html = fetch_serp_html(context, ENDPOINT + "?" + urllib.parse.urlencode(params),
                               provider_timeout(self.name, context))
        parsed = parse_results_page(html)
        if parsed.hits:
            return [SearchHit(title=h["title"][:200], url=h["url"], snippet=h["snippet"][:400],
                              engine=self.name, position=i + 1, query=query)
                    for i, h in enumerate(parsed.hits[:limit * 2])]
        if parsed.block:
            raise SourceUnavailableError(f"{self.name} blocked the request ({parsed.block})", detail=parsed.block)
        if parsed.empty:
            return []
        if parsed.looks_like_serp:
            raise ExtractionError("google-web results layout changed", detail="layout_changed")
        raise SourceUnavailableError("google-web returned no parseable page", detail="no_parseable_page")
