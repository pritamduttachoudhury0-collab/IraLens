# -*- coding: utf-8 -*-
"""Brave's public HTML search — no API key (distinct from the keyed API).

Brave's own index is separate from Bing. Public HTML may be walled; that is
reported and never solved. HTML result cards and embedded JSON are parsed
without executing JavaScript. No claim of live availability is made here.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Optional

from ...errors import ExtractionError, OperationTimeoutError, SourceUnavailableError
from ...provider_policy import provider_timeout
from ...reliability import classify_block
from ...search.schema import SearchFilters, SearchHit
from .base import EMULATED, NATIVE, POST, SearchBackend, fetch_serp_html
from .html_tree import Node, ResultTreeParser

ENDPOINT = "https://search.brave.com/search"
_PAGE_SIZE = 10
_TITLE_CLASSES = {"heading-serpresult", "result-header", "snippet-title", "title"}
_SNIPPET_CLASSES = {"snippet-description", "snippet-content", "description", "result-description"}
_JS_FIELD = re.compile(r'''["']?(url|title|description|page_age|age)["']?\s*:\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')''')
_URL_FIELD = re.compile(r'''["']?url["']?\s*:\s*''')
_DATA_FIELD = re.compile(r'''["']?data["']?\s*:\s*(\[)''')


@dataclass
class ParsedPage:
    hits: List[Dict[str, str]] = field(default_factory=list)
    block: Optional[str] = None
    looks_like_serp: bool = False
    empty: bool = False


def _external(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        return parts.scheme in ("http", "https") and bool(parts.netloc) and host != "search.brave.com"
    except ValueError:
        return False


def _published(value: str) -> Optional[str]:
    if not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T| )", value):
        return None
    try:
        return date.fromisoformat(value[:10]).isoformat()
    except ValueError:
        return None


def _string(value: str) -> str:
    if value.startswith('"'):
        try:
            return str(json.loads(value))
        except ValueError:
            return ""
    return value[1:-1].replace("\\'", "'").replace('\\"', '"').replace("\\/", "/")


def _object_end(text: str, start: int) -> int:
    depth = 0
    quote = ""
    escaped = False
    for pos in range(start, min(len(text), start + 8000)):
        char = text[pos]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return pos + 1
    return -1


def _web_items(value: Any) -> tuple[bool, List[Dict[str, str]], bool]:
    """Return (web structure found, valid hits, invalid non-empty structure)."""
    hits: List[Dict[str, str]] = []
    found = invalid = False
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            web = node.get("web")
            if isinstance(web, dict) and isinstance(web.get("results"), list):
                found = True
                before = len(hits)
                for item in web["results"]:
                    if not isinstance(item, dict):
                        continue
                    url, title = item.get("url"), item.get("title")
                    if isinstance(url, str) and _external(url) and isinstance(title, str) and title:
                        snippet = item.get("description")
                        published = item.get("page_age") or item.get("age")
                        hits.append({"url": url, "title": title,
                                     "snippet": snippet if isinstance(snippet, str) else "",
                                     "published": published if isinstance(published, str) else ""})
                if web["results"] and len(hits) == before:
                    invalid = True
            stack.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend(reversed(node))
    return found, hits, invalid


def _embedded(html: str) -> List[Dict[str, str]]:
    """Read data-like objects only; never execute JavaScript or eval strings."""
    decoder = json.JSONDecoder()
    for match in _DATA_FIELD.finditer(html):
        try:
            value, _ = decoder.raw_decode(html[match.start(1):])
        except ValueError:
            continue
        found, hits, _invalid = _web_items(value)
        if found:
            return hits
    out: List[Dict[str, str]] = []
    seen = set()
    for match in _URL_FIELD.finditer(html):
        start = html.rfind("{", max(0, match.start() - 2000), match.start())
        if start < 0 or start in seen:
            continue
        seen.add(start)
        end = _object_end(html, start)
        if end < 0:
            continue
        fragment = html[start:end]
        fields: Dict[str, str] = {}
        try:
            value = json.loads(fragment)
            if isinstance(value, dict):
                fields = {k: v for k, v in value.items() if isinstance(v, str)}
        except ValueError:
            fields = {m.group(1): _string(m.group(2)) for m in _JS_FIELD.finditer(fragment)}
        url = fields.get("url", "")
        title = fields.get("title", "")
        if _external(url) and title:
            out.append({"url": url, "title": title, "snippet": fields.get("description", ""),
                        "published": fields.get("page_age") or fields.get("age") or ""})
        if len(out) >= 100:
            break
    return out


def _select(tag: str, attrs: Dict[str, str]) -> bool:
    classes = set((attrs.get("class") or "").lower().split())
    kind = (attrs.get("data-type") or "").lower()
    return (tag in ("div", "li", "article") and
            (kind == "web" or bool(classes & {"snippet", "web-result", "result"}) and kind not in ("ad", "ads")))


def _from_root(root: Node) -> Optional[Dict[str, str]]:
    title = url = ""
    for node in root.walk():
        if node.tag != "a":
            continue
        href = node.attrs.get("href") or ""
        if not _external(href):
            continue
        if node.classes() & _TITLE_CLASSES or any(n.tag in ("h2", "h3") for n in node.walk()):
            title, url = node.text(), href
            break
        if not url and node.text():
            title, url = node.text(), href
    if not url or not title:
        return None
    snippet = ""
    for node in root.walk():
        if node.classes() & _SNIPPET_CLASSES and node.text():
            snippet = node.text()
            break
    if not snippet:
        for node in root.walk():
            if node.tag == "p" and node.text():
                snippet = node.text()
                break
    return {"url": url, "title": title, "snippet": snippet, "published": ""}


def parse_results_page(html: str) -> ParsedPage:
    parser = ResultTreeParser(_select)
    parser.feed(html or "")
    parser.close()
    parser.finish()
    hits = [hit for root in parser.roots if (hit := _from_root(root)) is not None]
    low = (html or "").lower()
    embedded_marker = bool(_DATA_FIELD.search(html or ""))
    explicit_web_empty = invalid_web = False
    if not hits and embedded_marker:
        hits = _embedded(html or "")
        if not hits:
            for match in _DATA_FIELD.finditer(html or ""):
                try:
                    value, _ = json.JSONDecoder().raw_decode((html or "")[match.start(1):])
                except ValueError:
                    continue
                found, web_hits, invalid = _web_items(value)
                invalid_web = invalid_web or invalid
                if found and not web_hits and not invalid:
                    explicit_web_empty = True
                    break
    unique: Dict[str, Dict[str, str]] = {}
    for hit in hits:
        unique.setdefault(hit["url"], hit)
    hits = list(unique.values())
    empty = not hits and not invalid_web and (explicit_web_empty or any(marker in low for marker in (
        "no results found", "no search results", "we couldn't find any results"))
        or bool(re.search(r'''["']?noResults["']?\s*:\s*true''', html or "")))
    looks = bool(parser.roots) or embedded_marker or any(marker in low for marker in
                ("heading-serpresult", "snippet-description", 'id="results"', 'data-type="web"'))
    return ParsedPage(hits=hits, looks_like_serp=looks, empty=empty,
                      block=classify_block(html or "") if not hits and not empty else None)


class BraveWebBackend(SearchBackend):
    name = "brave-web"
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
        timeout = provider_timeout(self.name, context)
        deadline = time.monotonic() + timeout
        limit = min(max(1, limit), 50)
        page = max(0, offset) // _PAGE_SIZE
        skip = max(0, offset) % _PAGE_SIZE
        hits: List[SearchHit] = []
        while len(hits) < limit:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OperationTimeoutError("brave-web search deadline exceeded", detail="timeout")
            if remaining >= timeout - 0.01:
                remaining = timeout
            params: Dict[str, Any] = {"q": query, "source": "web"}
            if page:
                params["offset"] = page
            if filters.language:
                params["ui_lang"] = filters.language
            elif filters.region:
                params["ui_lang"] = filters.region
            html = fetch_serp_html(context, ENDPOINT + "?" + urllib.parse.urlencode(params),
                                   max(0.001, remaining))
            parsed = parse_results_page(html)
            if parsed.hits:
                hits.extend(SearchHit(title=h["title"][:200], url=h["url"], snippet=h["snippet"][:400],
                                      engine=self.name, position=0, query=query,
                                      published_at=_published(h.get("published") or ""))
                            for h in parsed.hits[skip:])
                if len(parsed.hits) < _PAGE_SIZE:
                    break
                skip = 0
                page += 1
                continue
            if parsed.block:
                raise SourceUnavailableError(f"{self.name} blocked the request ({parsed.block})",
                                             detail=parsed.block)
            if parsed.empty:
                break
            if parsed.looks_like_serp:
                raise ExtractionError("brave-web results layout changed", detail="layout_changed")
            raise SourceUnavailableError("brave-web returned no parseable page", detail="no_parseable_page")
        for position, hit in enumerate(hits[:limit], 1):
            hit.position = position
        return hits[:limit]
