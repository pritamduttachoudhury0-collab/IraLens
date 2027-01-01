# -*- coding: utf-8 -*-
"""Bing keyless HTML search.

The parser accepts Bing's classic `li.b_algo` and newer div/result wrappers.
An explicit no-results message is distinct from a changed layout or a wall.
"""
from __future__ import annotations

import base64
import binascii
import urllib.parse
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

from ...errors import ExtractionError, SourceUnavailableError
from ...provider_policy import provider_timeout
from ...reliability import classify_block
from ...search.schema import SearchFilters, SearchHit
from .base import EMULATED, NATIVE, POST, UNSUPPORTED, SearchBackend, fetch_serp_html
from .html_tree import Node as _Node, VOID as _VOID

ENDPOINT = "https://www.bing.com/search?q={q}"
_NO_RESULTS_MARKERS = ("there are no results", "did not match any documents", "no results found",
                       "we couldn't find any results", "no results for")


def decode_bing_url(href: str) -> str:
    """Decode Bing's `u=a1<base64url>`; never turn a malformed link into a hit."""
    if href.startswith("//"):
        href = "https:" + href
    try:
        parts = urllib.parse.urlsplit(href)
    except ValueError:
        return href
    if not parts.netloc and parts.path.startswith(("/ck/", "/aclick")):
        parts = urllib.parse.urlsplit("https://www.bing.com" + href)
    host = (parts.hostname or "").lower().rstrip(".")
    if host == "bing.com" or host.endswith(".bing.com"):
        if parts.path.startswith(("/ck/", "/aclick")):
            params = urllib.parse.parse_qs(parts.query)
            for key in ("u", "url"):
                for token in params.get(key, []):
                    if token.startswith(("http://", "https://")):
                        return token
                    if token.startswith("a1"):
                        payload = token[2:]
                        payload += "=" * (-len(payload) % 4)
                        try:
                            target = base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8")
                            if target.startswith(("http://", "https://")):
                                return target
                        except (ValueError, UnicodeError, binascii.Error):
                            continue
    return href


@dataclass
class ParsedPage:
    hits: List[Dict[str, str]] = field(default_factory=list)
    block: Optional[str] = None
    looks_like_serp: bool = False
    empty: bool = False
    #: "primary" | "degraded_parse" | "" (no hits). Lets the caller tell
    #: full-fidelity Bing markup from results recovered by the fallback pass.
    parse_strategy: str = ""


class _BingParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hits: List[Dict[str, str]] = []
        self.saw_serp = False
        self._root: Optional[_Node] = None
        self._stack: List[_Node] = []

    def _finish(self) -> None:
        if self._root is None:
            return
        root = self._root
        self._root = None
        self._stack = []
        title = url = ""
        for node in root.walk():
            if node.tag not in ("h2", "h3") and not (node.classes() & {"b_title", "b_algoheader", "tilk"}):
                continue
            anchors = [node] if node.tag == "a" else [n for n in node.walk() if n.tag == "a"]
            for anchor in anchors:
                href = decode_bing_url(anchor.attrs.get("href") or "")
                if _external(href) and anchor.text():
                    title, url = anchor.text(), href
                    break
            if url:
                break
        if not url:
            return
        snippets = []
        for node in root.walk():
            if node.tag == "p" and node.text():
                snippets.append(node.text())
        if not snippets:
            for node in root.walk():
                if (node.classes() & {"b_caption", "b_snippet", "b_algoslug"}
                        or any(c.startswith("b_lineclamp") for c in node.classes())) and node.text():
                    snippets.append(node.text())
        snippet = snippets[0] if snippets else ""
        self.hits.append({"title": title, "url": url, "snippet": snippet})

    def handle_starttag(self, tag, attrs):
        attr = {k: v or "" for k, v in attrs}
        classes = set((attr.get("class") or "").lower().split())
        if attr.get("id") == "b_results" or classes & {"b_results", "b_algo", "b_algoheader", "b_caption"}:
            self.saw_serp = True
        if "b_algo" in classes and tag in ("li", "div", "article", "section"):
            if self._root is not None:
                self._finish()
            self._root = _Node(tag, attr)
            self._stack = [self._root]
            return
        if self._root is None:
            return
        node = _Node(tag, attr)
        self._stack[-1].children.append(node)
        if tag not in _VOID:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self._root is None:
            return
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                if not self._stack:
                    self._finish()
                break

    def handle_data(self, data):
        if self._root is not None and self._stack:
            self._stack[-1].children.append(data)



class _TreeBuilder(HTMLParser):
    """Build a small full-page tree for the generic fallback pass."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", {})
        self._stack: List[_Node] = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, {k: v or "" for k, v in attrs})
        self._stack[-1].children.append(node)
        if tag not in _VOID:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                break

    def handle_data(self, data):
        self._stack[-1].children.append(data)


def _fallback_hits(html: str) -> List[Dict[str, str]]:
    """Conservative generic pass: block elements holding an <h2><a>.

    Deliberately dumb — it only needs to recover some correct results when
    Bing's markup drifts. It never invents a URL: every hit comes from an
    href actually present in the page, run through the same decode and
    _external validation as the primary parser.
    """
    builder = _TreeBuilder()
    try:
        builder.feed(html or "")
        builder.close()
    except Exception:
        return []
    hits: List[Dict[str, str]] = []
    seen: set = set()
    for block in builder.root.walk():
        if block.tag not in ("li", "div", "article", "section"):
            continue
        title = url = ""
        for node in block.walk():
            if node is block or node.tag != "h2":
                continue
            for anchor in node.walk():
                if anchor.tag != "a":
                    continue
                href = decode_bing_url(anchor.attrs.get("href") or "")
                if _external(href) and anchor.text():
                    title, url = anchor.text(), href
                    break
            if url:
                break
        if not url or url in seen:
            continue
        seen.add(url)
        snippet = ""
        for node in block.walk():
            if node.tag == "p" and node.text():
                snippet = node.text()
                break
        hits.append({"title": title, "url": url, "snippet": snippet})
    return hits

def _external(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return not ((host == "bing.com" or host.endswith(".bing.com"))
                and parts.path.startswith(("/ck/", "/aclick")))


def parse_results_page(html: str) -> ParsedPage:
    parser = _BingParser()
    parser.feed(html or "")
    parser.close()
    parser._finish()
    unique: Dict[str, Dict[str, str]] = {}
    for hit in parser.hits:
        if hit["url"] not in unique:
            unique[hit["url"]] = hit
    hits = list(unique.values())
    low = (html or "").lower()
    empty = not hits and any(marker in low for marker in _NO_RESULTS_MARKERS)
    strategy = "primary" if hits else ""
    block = classify_block(html or "") if not hits and not empty else None
    if not hits and not empty and block is None:
        # Markup drift: the primary b_algo pass found nothing on a page that
        # is neither an explicit empty result nor a wall. Try the generic
        # pass before declaring the layout changed.
        recovered = _fallback_hits(html)
        if recovered:
            hits = recovered
            strategy = "degraded_parse"
    return ParsedPage(hits=hits, looks_like_serp=parser.saw_serp or bool(hits), empty=empty,
                      block=None if hits else block, parse_strategy=strategy)


class BingBackend(SearchBackend):
    name = "bing"
    paginated = True
    handled = {"language": NATIVE, "include_domains": EMULATED, "file_type": EMULATED,
               "date_from": POST, "date_to": POST, "exclude_domains": POST, "region": UNSUPPORTED}

    def build_query(self, query: str, filters: SearchFilters) -> str:
        parts = [query]
        if filters.include_domains:
            parts.insert(0, f"site:{filters.include_domains[0]}")
        if filters.file_type:
            parts.append(f"filetype:{filters.file_type}")
        return " ".join(parts)

    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        timeout = provider_timeout(self.name, context)
        url = ENDPOINT.format(q=urllib.parse.quote_plus(query))
        if offset:
            url += f"&first={int(offset) + 1}"
        lang = filters.language
        if not lang:
            from ..language import detect_language
            info = detect_language(query)
            lang = info.lang if not info.is_latin or info.lang != "en" else ""
        if lang:
            url += f"&setlang={urllib.parse.quote_plus(lang)}"
        html = fetch_serp_html(context, url, timeout)
        page = parse_results_page(html)
        if page.hits:
            return [SearchHit(title=h["title"], url=h["url"], snippet=h["snippet"][:400],
                              engine=self.name, position=i + 1, query=query,
                              raw={"parse_strategy": page.parse_strategy} if page.parse_strategy else {})
                    for i, h in enumerate(page.hits[: limit * 2])]
        if page.block:
            raise SourceUnavailableError(f"{self.name} blocked the request ({page.block})",
                                         hint="wait before retrying, or use another engine", detail=page.block)
        if page.empty:
            return []
        if page.looks_like_serp:
            raise ExtractionError(f"{self.name} results layout not recognized", detail="layout_changed")
        raise SourceUnavailableError(f"{self.name} returned no parseable page", detail="no_parseable_page")
