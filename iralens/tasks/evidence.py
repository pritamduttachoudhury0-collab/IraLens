# -*- coding: utf-8 -*-
"""Passage-based verification. Keywords alone are never a verified claim."""

from __future__ import annotations

import re
from html import unescape
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .. import content_guard
from ..model import utc_now_iso
from ..search.freshness_extract import extract_date
from ..search.querytext import term_set
from ..search.urls import canonical_url, domain_of
from .schema import TaskRequirement

DIRECTORIES = frozenset({"indiamart.com", "tradeindia.com", "exportersindia.com", "justdial.com",
                         "sulekha.com", "alibaba.com", "made-in-china.com", "globalsources.com",
                         "yellowpages.com", "yelp.com", "facebook.com", "linkedin.com", "instagram.com"})
_PRIMARY = frozenset({"arxiv.org", "api.crossref.org", "crossref.org", "doi.org", "github.com", "api.github.com", "aai.aero", "heathrow.com", "gatwickairport.com", "jfkairport.com", "newarkairport.com", "bengaluruairport.com", "parisaeroport.fr"})
_SHIP = re.compile(r"\b(ship(?:s|ped|ping|ment|ments)?|deliver(?:s|ed|ing|y|ies)?|dispatch(?:es|ed|ing)?|courier|service(?:s|d|able)?|coverage|available|serve(?:s|d)?|cover(?:s|ed)?|transport)\b", re.IGNORECASE)
_POSITIVE = re.compile(r"\b(?:we\s+)?(?:ship|ships|deliver|delivers|dispatch|dispatches|serve|serves|cover|covers)\b|\b(?:shipping|delivery|service|coverage|dispatch|courier)\s+(?:is\s+|are\s+|now\s+|currently\s+)?(?:available|provided|offered|possible|supported|covered)\b|\b(?:serviceable|deliverable|eligible|available for delivery|delivery available|shipping available)\b|\b(?:delivery|shipping|service)\s+(?:locations?|areas?|coverage|states?|regions?)\s*[:=]", re.IGNORECASE)
_NEGATIVE = re.compile(r"\b(?:do|does|did|will|can|could|would|is|are|was|were)\s+not\s+(?:currently\s+|yet\s+)?(?:ship|deliver|dispatch|serve|cover|service|available)\b|\b(?:not|no|never|cannot|can['’]t|won['’]t|don't|doesn't|unavailable|unsupported|not serviceable|not deliverable|non-serviceable|non-deliverable)\b|\b(?:except|excluding|exclude|excludes|outside|not available|no delivery|no shipping|not covered)\b", re.IGNORECASE)
_NATION = re.compile(r"\b(?:all(?:\s+of)?\s+India|pan[- ]?India|India[- ]?wide|nationwide|across\s+India|throughout\s+India|anywhere\s+in\s+India|all\s+(?:Indian\s+)?(?:states|locations|pin\s*codes|pincodes)|everywhere\s+in\s+India|all\s+over\s+India)\b", re.IGNORECASE)
_ANSWER = re.compile(r"\b(?:is|are|was|were|equals?|means?|code|published|released|announced|reported|found|shows?|states?|confirms?|according|effective|date|result|value|amount|cost|price|rate|percent|percentage|located|located in|serves?|operates?)\b", re.IGNORECASE)
_GENERIC = frozenset("a an and are as at be by can did do does find for from give how in is it latest list me of on or paper please provide show tell that the these this to was what when where which who with would about information source official details answer question request evidence verify shipping supplier suppliers vendor vendors product location establish requested fact supporting passage keyword match".split())


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _url(value: Any) -> str:
    return str(_field(value, "url", "") or "")


def _metadata(value: Any) -> Dict[str, Any]:
    metadata = _field(value, "metadata", {})
    provenance = _field(value, "provenance", {})
    return {**(metadata if isinstance(metadata, dict) else {}), **(provenance if isinstance(provenance, dict) else {})}


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return str(_field(value, "content", "") or _field(value, "text", "") or "")


def _clean_markup(text: str) -> str:
    if "<" in text and re.search(r"</?(?:p|div|article|li|h[1-6]|html|body|a|span)\b", text, re.IGNORECASE):
        text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", text, flags=re.IGNORECASE | re.DOTALL)
        text = re.sub(r"</(?:p|div|li|h[1-6]|article|section|tr)>|<br\s*/?>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
    return unescape(text)


def passages(text: str) -> List[str]:
    """Visible, bounded passages. Keep exact whitespace inside plain text."""
    text = _clean_markup(text)
    parts = re.split(r"(?<=[.!?])\s+|\n+|;\s+", text)
    return [part.strip() for part in parts if part.strip() and len(part.strip()) <= 1800]


def links(text: str, base_url: str) -> List[Dict[str, str]]:
    """Extract Markdown/HTML links for supplier catalogs and official feeds."""
    from html.parser import HTMLParser
    from urllib.parse import urljoin

    found: List[Dict[str, str]] = []
    for label, href in re.findall(r"\[([^\]]+)\]\(([^\s)]+)(?:\s+[^)]*)?\)", text or ""):
        found.append({"label": label.strip(), "url": urljoin(base_url, href.strip())})

    class Parser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.href = ""
            self.label: List[str] = []

        def handle_starttag(self, tag, attrs):
            if tag == "a":
                self.href = dict(attrs).get("href", "")
                self.label = []

        def handle_data(self, data):
            if self.href:
                self.label.append(data)

        def handle_endtag(self, tag):
            if tag == "a" and self.href:
                found.append({"label": " ".join("".join(self.label).split()), "url": urljoin(base_url, self.href)})
                self.href = ""

    try:
        Parser().feed(text or "")
    except Exception:
        pass
    seen = set()
    output = []
    for item in found:
        if not item["url"].startswith(("http://", "https://")):
            continue
        key = canonical_url(item["url"])
        if key and key not in seen:
            seen.add(key)
            output.append(item)
    return output


def directory_domain(url: str) -> bool:
    host = domain_of(url)
    return any(host == d or host.endswith("." + d) for d in DIRECTORIES)


def source_type(url: str, role: str, entity: Dict[str, str], candidate_url: str = "") -> str:
    host = domain_of(url)
    if not host:
        return "unknown"
    if host in {"web.archive.org", "archive.org"} or role == "archive":
        return "archive"
    if directory_domain(url):
        return "secondary"
    expected = entity.get("canonical_url", "")
    if expected and domain_of(expected) == host:
        return "primary"
    if host in _PRIMARY or host.endswith(".gov") or host.endswith(".gov.in") or host.endswith(".nic.in"):
        return "primary"
    if candidate_url and domain_of(candidate_url) == host:
        return "primary"
    if role in ("primary", "primary_discovery", "official_feed", "official_route", "policy", "catalog"):
        return "primary" if expected or candidate_url or role in ("policy", "catalog") else "unknown"
    return "secondary" if role in ("directory", "independent", "discovery", "registry") else "unknown"


def dates(value: Any) -> Dict[str, str]:
    metadata = _metadata(value)
    article = metadata.get("article_dates")
    article = article if isinstance(article, dict) else {}
    published = str(article.get("published_at") or metadata.get("published_at") or metadata.get("publication_date") or _field(value, "published_at", "") or "")
    modified = str(article.get("modified_at") or metadata.get("modified_at") or metadata.get("last_modified") or "")
    kind = str(article.get("date_kind") or metadata.get("date_kind") or ("publication" if published else "revision" if modified else ""))
    archive = metadata.get("archive")
    if isinstance(archive, dict) and archive.get("timestamp"):
        return {"published_at": published, "modified_at": modified, "date_kind": kind,
                "archive_timestamp": str(archive["timestamp"]), "retrieved_at": str(_field(value, "retrieved_at", "") or utc_now_iso())}
    return {"published_at": published, "modified_at": modified, "date_kind": kind,
            "retrieved_at": str(_field(value, "retrieved_at", "") or utc_now_iso())}


def _identifier_in_url(url: str, identifier: str, kind: str) -> bool:
    if not identifier:
        return False
    path = urlsplit(url).path.casefold()
    value = identifier.casefold().rstrip(".")
    if kind == "arxiv":
        return bool(re.search(rf"/(?:abs|pdf|html)/{re.escape(value)}(?:v\d+)?(?:\.pdf)?(?:/|$)", path))
    if kind == "doi":
        if domain_of(url) == "doi.org":
            return path.strip("/") == value
        return bool(re.search(rf"(?<![\w/]){re.escape(value)}(?![\w/])", path))
    if kind == "github":
        return bool(re.search(rf"(?:^|/){re.escape(value)}(?:/|$)", path))
    return value in path


def _identifier_in_text(text: str, identifier: str, kind: str) -> bool:
    if not identifier:
        return False
    if kind == "arxiv":
        return bool(re.search(rf"(?<![\w.]){re.escape(identifier)}(?:v\d+)?(?![\w.])", text, re.IGNORECASE))
    if kind == "iata":
        return bool(re.search(rf"\b(?:IATA(?:\s+code)?|airport\s+code|code)\s*[:=\-]?\s*{re.escape(identifier)}\b|\bIATA\s*[:=]\s*{re.escape(identifier)}\b", text, re.IGNORECASE))
    return identifier.casefold() in text.casefold()


def _location_match(text: str, location: str) -> bool:
    if not location:
        return False
    low = text.casefold()
    if re.search(rf"(?<!\w){re.escape(location.casefold())}(?!\w)", low):
        return True
    if location.casefold() in ("assam", "guwahati", "dibrugarh", "shillong", "silchar", "jorhat", "tezpur", "nagaon"):
        if re.search(r"\b(?:north[ -]?east(?:ern)?(?:\s+India)?|northeast(?:ern)?(?:\s+India)?|seven\s+sister\s+states)\b", low):
            return True
        return bool(_NATION.search(low))
    return bool(location.casefold() == "india" and _NATION.search(low))


def shipping_support(text: str, location: str) -> Optional[str]:
    """Return positive/negative only when the passage actually states coverage."""
    if not location or not _location_match(text, location):
        return None
    low = text.casefold()
    if not _SHIP.search(text):
        return None
    loc = re.escape(location.casefold())
    exclusion = re.search(rf"\b(?:except|excluding|exclude|excludes|outside|not\s+(?:available|serviceable|deliverable)\s+(?:in|to))\s*(?:the\s+)?(?:states?\s+of\s+)?(?:[^.;]{{0,80}}?\b{loc}\b|[^.;]{{0,60}}?\b(?:north[ -]?east(?:ern)?(?:\s+India)?|northeast(?:ern)?(?:\s+India)?))", low)
    if exclusion:
        return "negative"
    if re.search(rf"\b(?:do|does|did|will|can|could|would|is|are|was|were)\s+not\s+(?:currently\s+|yet\s+)?(?:ship|deliver|dispatch|serve|cover|service)\b[^.;]{{0,70}}\b{loc}\b", low):
        return "negative"
    if re.search(rf"\b(?:no|never|cannot|can['’]t|won['’]t|don't|doesn't)\s+(?:shipping|delivery|service|ship|deliver|dispatch|serve|cover)\b[^.;]{{0,70}}\b{loc}\b", low):
        return "negative"
    if re.search(rf"\b{loc}\b[^.;]{{0,35}}\b(?:not\s+(?:serviceable|deliverable|available)|unavailable|unsupported|no\s+(?:shipping|delivery|service))\b", low):
        return "negative"
    if re.search(rf"\b{loc}\b[^.;]{{0,35}}\b(?:serviceable|deliverable|eligible|available)\b", low):
        return "positive"
    if re.search(rf"\b(?:ship|ships|deliver|delivers|dispatch|dispatches|serve|serves|cover|covers)\b[^.;]{{0,100}}\b{loc}\b", low):
        return "positive"
    if re.search(rf"\b(?:shipping|delivery|service|coverage|dispatch|courier)\s+(?:is\s+|are\s+|now\s+|currently\s+)?(?:available|provided|offered|possible|supported|covered)\b[^.;]{{0,100}}\b{loc}\b", low):
        return "positive"
    if re.search(rf"\b(?:delivery|shipping|service)\s+(?:locations?|areas?|coverage|states?|regions?)\s*[:=]\s*[^.;]{{0,100}}\b{loc}\b", low):
        return "positive"
    if _NATION.search(low) and _POSITIVE.search(text) and not _NEGATIVE.search(text):
        return "positive"
    return None


def _expected(value: Any) -> List[str]:
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [str(value).strip()] if str(value).strip() else []


def _matches_expected(text: str, expected: Any) -> bool:
    values = _expected(expected)
    return not values or any(re.search(rf"(?<!\w){re.escape(v)}(?!\w)", text, re.IGNORECASE) for v in values)


def _subject_words(text: str) -> List[str]:
    return [word for word in term_set(text) if len(word) > 2 and word.casefold() not in _GENERIC and not word.isdigit()]


def _assertion(passage: str, requirement: TaskRequirement, request: str) -> bool:
    words = _subject_words(request) if request and requirement.text.startswith("Establish the requested fact") else _subject_words(requirement.text)
    if not words:
        words = _subject_words(request)
    low = passage.casefold()
    present = [word for word in words if re.search(rf"(?<!\w){re.escape(word)}(?!\w)", low)]
    minimum = min(2, len(words)) if len(words) > 1 else 1
    if len(present) < minimum:
        return False
    alternatives = "|".join(re.escape(word) for word in present)
    predicate = r"\b(?:is|are|was|were|equals?|means?|code|published|released|announced|reported|found|shows?|states?|confirms?|effective|date|result|value|amount|cost|price|rate|percent|percentage|located|serves?|operates?|ships?|delivers?|supports?|offers?|provides?|allows?|available|yes|true|confirmed)\b"
    return bool(re.search(rf"\b(?:{alternatives})\b[^.!?]{{0,80}}{predicate}|{predicate}[^.!?]{{0,80}}\b(?:{alternatives})\b", low))


def _expected_assertion(passage: str, expected: Any, requirement: TaskRequirement, request: str) -> str:
    if isinstance(expected, bool):
        if not _assertion(passage, requirement, request):
            return ""
        negative = bool(re.search(r"\b(?:not|never|no|false|incorrect|wrong|doesn't|isn't|wasn't|cannot|can't|unavailable)\b", passage, re.IGNORECASE))
        return "positive" if expected and not negative else "negative" if not expected and negative else ""
    values = _expected(expected)
    if not values:
        return ""
    for value in values:
        match = re.search(rf"(?<!\w){re.escape(value)}(?!\w)", passage, re.IGNORECASE)
        if not match:
            continue
        before = passage[max(0, match.start() - 65):match.start()]
        after = passage[match.end():match.end() + 65]
        if re.search(r"\b(?:not|never|no|false|incorrect|wrong|doesn't|isn't|wasn't|cannot)\b[^.;]{0,35}$", before, re.IGNORECASE) or re.search(r"^\s*(?:is\s+)?(?:not|never|false|incorrect|wrong)\b", after, re.IGNORECASE):
            return "negative" if _assertion(passage, requirement, request) or re.search(r"\b(?:is|are|was|were|equals?|value|code|amount|rate|price|result|published|released|date)\b", before + " " + after, re.IGNORECASE) else ""
        if _assertion(passage, requirement, request) or re.search(r"\b(?:is|are|was|were|equals?|value|code|amount|rate|price|result|published|released|date)\s*[:=]?\s*$", before, re.IGNORECASE):
            return "positive"
    return ""


def evaluate(requirement: TaskRequirement, value: Any, *, role: str, entity: Dict[str, str],
             request: str = "", candidate_url: str = "") -> List[Dict[str, Any]]:
    """Return supporting/contradicting passages, never mark a claim from snippets."""
    text = _text(value)
    if not text.strip():
        return []
    url = _url(value) or candidate_url
    if not url:
        return []
    title = str(_field(value, "title", "") or "")
    kind = requirement.kind
    source = source_type(url, role, entity, candidate_url)
    metadata = _metadata(value)
    if metadata.get("archive") or str(_field(value, "retrieval_method", "") or metadata.get("retrieval_method", "")).startswith("archive:"):
        source = "archive"
    historical = bool(requirement.date or re.search(r"\b(historical|archive|in\s+(?:19|20)\d{2})\b", request, re.IGNORECASE))
    if source == "archive" and kind in ("fact", "shipping") and not historical:
        return []
    if source == "archive" and requirement.date:
        archive_stamp = dates(value).get("published_at") or dates(value).get("archive_timestamp", "")
        if not archive_stamp.replace("-", "").startswith(requirement.date.replace("-", "")):
            return []
    flags = list(_field(value, "security_flags", []) or metadata.get("security_flags", []) or [])
    flags = list(dict.fromkeys([*flags, *content_guard.scan(text)]))
    if any(flag.startswith("prompt_injection") for flag in flags):
        return []
    location = requirement.location or entity.get("location", "")
    identifier = str(requirement.expected or entity.get("identifier", "")) if kind == "entity" else entity.get("identifier", "")
    id_type = entity.get("identifier_type", "")
    if id_type == "arxiv" and identifier and domain_of(url) == "arxiv.org":
        match = re.search(r"/(?:abs|pdf|html)/([^/]+)", urlsplit(url).path, re.IGNORECASE)
        if match and not _identifier_in_url(url, identifier, id_type):
            return []
    if id_type == "doi" and identifier and domain_of(url) == "doi.org" and urlsplit(url).path.strip("/") and not _identifier_in_url(url, identifier, id_type):
        return []
    result: List[Dict[str, Any]] = []
    for index, passage in enumerate(passages(text), start=1):
        support = ""
        low = passage.casefold()
        passage_stamp = ""
        date_evidence = ""
        if kind == "shipping":
            if source not in ("primary", "archive"):
                continue
            support = shipping_support(passage, location) or ""
        elif kind == "entity":
            if identifier and id_type in ("arxiv", "doi", "github"):
                wrong_arxiv = id_type == "arxiv" and domain_of(url) == "arxiv.org" and re.search(r"/(?:abs|pdf|html)/([^/]+)", urlsplit(url).path, re.IGNORECASE)
                if wrong_arxiv and not _identifier_in_url(url, identifier, id_type):
                    continue
                if _identifier_in_url(url, identifier, id_type) and (index == 1 or _identifier_in_text(passage, identifier, id_type)):
                    support = "positive"
                elif source == "primary" and _identifier_in_text(passage, identifier, id_type):
                    support = "positive"
            elif identifier and id_type == "iata":
                if _identifier_in_text(passage, identifier, id_type) or (source == "primary" and identifier.casefold() in low and re.search(r"\bairport\b", f"{title} {passage}", re.IGNORECASE)):
                    support = "positive"
            elif requirement.entity or entity.get("company") or entity.get("airport"):
                name = str(requirement.entity or entity.get("company") or entity.get("airport") or "")
                if name.casefold() in f"{title} {passage}".casefold() and (source == "primary" or _ANSWER.search(passage)):
                    support = "positive"
        elif kind == "official_route":
            path = urlsplit(url).path.casefold()
            if source == "primary" and (re.search(r"(?:release|changelog|feed|rss|atom|decision|notification|order|announcement|news)", path + " " + title, re.IGNORECASE) or
                                         re.search(r"\b(?:official feed|release notes|official releases|official decisions|rss|atom)\b", passage, re.IGNORECASE)):
                support = "positive"
        elif kind == "release":
            if source not in ("primary", "archive"):
                continue
            subject = requirement.entity or entity.get("company", "") or entity.get("title", "") or entity.get("airport", "")
            if subject and subject.casefold() not in f"{title} {passage}".casefold():
                words = _subject_words(subject)
                if not words or not any(word in low for word in words):
                    continue
            if not _matches_expected(passage, requirement.expected):
                continue
            explicit, date_evidence = extract_date(passage, "")
            stamp = explicit or dates(value).get("published_at") or extract_date(passage, url)[0]
            if stamp and (re.search(r"\b(released|release|published|announced|decision|order|notification|update|version)\b", f"{title} {passage}", re.IGNORECASE) or requirement.expected):
                passage_stamp = explicit or ""
                support = "positive"
        elif kind in ("fact", "custom", "date"):
            if requirement.expected is not None:
                support = _expected_assertion(passage, requirement.expected, requirement, request)
            elif requirement.expected is None:
                if id_type in ("arxiv", "doi") and source == "primary" and _identifier_in_url(url, identifier, id_type):
                    if re.search(r"\b(author|authors|who wrote|written by)\b", request, re.IGNORECASE):
                        if re.search(r"\b(author|authors|written by|by)\b", passage, re.IGNORECASE) and index <= 8:
                            support = "positive"
                    elif re.search(r"\b(title|called|named)\b", request, re.IGNORECASE):
                        if title and (title.casefold() in passage.casefold() or index == 1):
                            support = "positive"
                    elif re.search(r"\b(date|when|published|submitted)\b", request, re.IGNORECASE):
                        if re.search(r"\b(published|submitted|date)\b", passage, re.IGNORECASE) and (dates(value).get("published_at") or extract_date(passage, url)[0]):
                            support = "positive"
                    elif re.search(r"\b(abstract|summary|say|about|find|show|describe|what does)\b", request, re.IGNORECASE):
                        if re.search(r"\babstract\b", passage, re.IGNORECASE) or (index <= 3 and len(passage.split()) >= 8):
                            support = "positive"
                if not support and id_type == "iata" and re.search(r"\b(iata|airport code|code)\b", request, re.IGNORECASE):
                    if _identifier_in_text(passage, identifier, id_type):
                        support = "positive"
                    elif not identifier and re.search(r"\b(?:IATA(?:\s+code)?|airport\s+code|code)\s*[:=\-]?\s*[A-Z]{3}\b", passage, re.IGNORECASE):
                        if entity.get("airport", "").casefold() in f"{title} {passage}".casefold() or entity.get("location", "").casefold() in f"{title} {passage}".casefold():
                            support = "positive"
                if not support and not (id_type == "iata" and re.search(r"\b(iata|airport code|code)\b", request, re.IGNORECASE)):
                    if _assertion(passage, requirement, request):
                        support = "positive"
            if kind == "date" and not (dates(value).get("published_at") or extract_date(passage, url)[0]):
                support = ""
        if not support:
            continue
        if kind == "entity" and identifier and title and index == 1 and not _identifier_in_text(passage, identifier, id_type):
            passage = title
        if requirement.expected is False and kind in ("fact", "custom") and support == "positive":
            support = "negative" if re.search(r"\b(not|no|never|false|doesn't|cannot)\b", passage, re.IGNORECASE) else ""
        if not support:
            continue
        if requirement.date and kind == "release":
            stamp = passage_stamp or dates(value).get("published_at") or extract_date(passage, url)[0] or ""
            if not stamp.startswith(requirement.date):
                continue
        if requirement.domain and domain_of(url) != requirement.domain.lower().removeprefix("www."):
            continue
        date_data = dates(value)
        if passage_stamp:
            date_data.update(published_at=passage_stamp, date_kind="publication", date_evidence="passage:" + date_evidence)
        if not date_data.get("published_at"):
            found, evidence = extract_date(passage, url)
            if found and re.search(r"\b(published|released|dated|effective|updated|last modified)\b", passage, re.IGNORECASE):
                date_data["published_at"] = found
                date_data["date_kind"] = "publication" if not re.search(r"\b(updated|last modified)\b", passage, re.IGNORECASE) else "revision"
                date_data["date_evidence"] = "passage:" + evidence
        result.append({"url": url, "canonical_url": canonical_url(url) or url, "title": title,
                       "passage": passage[:1000], "passage_index": index, "source_type": source,
                       "role": role, "support": support, "requirement_id": requirement.id,
                       **date_data, "security_flags": flags})
    return result


def identity(value: Any, product: str, *, candidate_url: str = "") -> Optional[Dict[str, Any]]:
    """A vendor's own page must identify it and the requested product/category."""
    url = _url(value) or candidate_url
    if not url or directory_domain(url):
        return None
    title = str(_field(value, "title", "") or "")
    text = _text(value)
    if not text.strip() and not title:
        return None
    source = "archive" if domain_of(url) in ("web.archive.org", "archive.org") or _metadata(value).get("archive") else "primary"
    words = _subject_words(product)
    haystack = f"{title} {text}".casefold()
    if words:
        if not any(word in haystack or (word.endswith("s") and word[:-1] in haystack) for word in words):
            return None
    for passage in passages(text):
        if words and not any(word in passage.casefold() or (word.endswith("s") and word[:-1] in passage.casefold()) for word in words):
            continue
        if re.search(r"\b(supplier|manufacturer|distributor|vendor|wholesaler|dealer|catalog|product|we|our|ours)\b", passage, re.IGNORECASE):
            return {"url": url, "title": title, "passage": passage[:1000], "source_type": source}
    if title and words and any(word in title.casefold() for word in words) and re.search(r"\b(?:supplier|manufacturer|distributor|vendor|wholesaler|dealer)\b", title, re.IGNORECASE):
        if re.search(r"\b(?:we|our|ours|company|contact us|shipping|delivery)\b", text, re.IGNORECASE):
            return {"url": url, "title": title, "passage": title, "source_type": source}
    return None


def resolve(items: List[Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Primary evidence wins over secondary; dated primaries can settle conflicts."""
    positive = [i for i in items if i.get("support") == "positive"]
    negative = [i for i in items if i.get("support") == "negative"]
    if positive and negative:
        primary_pos = [i for i in positive if i.get("source_type") == "primary"]
        primary_neg = [i for i in negative if i.get("source_type") == "primary"]
        if primary_pos and primary_neg:
            dated = [i for i in primary_pos + primary_neg if i.get("published_at") and i.get("date_kind") == "publication"]
            if len({i.get("published_at") for i in dated}) >= 2:
                latest = max(dated, key=lambda i: i["published_at"])
                return ("verified" if latest.get("support") == "positive" else "contradicted", [latest],
                        [{"explanation": "Dated primary evidence disagrees; the latest original dated document is preferred.",
                          "evidence_ids": [i["id"] for i in positive + negative if i.get("id")]}])
            return "conflicting", primary_pos + primary_neg, [{"explanation": "Primary sources disagree and no dated original settles it.",
                    "evidence_ids": [i["id"] for i in positive + negative if i.get("id")]}]
        if primary_pos:
            return "verified", primary_pos, [{"explanation": "Secondary evidence disagrees; primary evidence is preferred.",
                    "evidence_ids": [i["id"] for i in positive + negative if i.get("id")]}]
        if primary_neg:
            return "contradicted", primary_neg, [{"explanation": "Secondary evidence disagrees; primary evidence is preferred.",
                    "evidence_ids": [i["id"] for i in positive + negative if i.get("id")]}]
        return "conflicting", positive + negative, [{"explanation": "Sources disagree; no primary source settles it.",
                "evidence_ids": [i["id"] for i in positive + negative if i.get("id")]}]
    if positive:
        return "verified", positive, []
    if negative:
        return "contradicted", negative, []
    return "not_found", [], []
