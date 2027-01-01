# -*- coding: utf-8 -*-
"""Compile common search operators into a provider-independent query plan.

The plan keeps the original query for provenance, removes operators that have
structured equivalents before reformulation, and preserves exact phrases and
negative terms for provider queries. Verification is deliberately three-state:
missing page text or dates are UNKNOWN, never silently upgraded to PASS.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from .querytext import quoted_phrases, term_set
from .schema import FilterError, SearchFilters, normalize_domain

_QUOTED_SPAN = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d')
_SITE_OPERATOR = re.compile(
    r"\bsite:([A-Za-z0-9][A-Za-z0-9._-]*(?:/[^\s\"\u201d]+)?)",
    re.IGNORECASE,
)
_FILETYPE_OPERATOR = re.compile(r"\bfiletype:([^\s]+)", re.IGNORECASE)
_DATE_OPERATOR = re.compile(r"\b(after|before):([^\s]+)", re.IGNORECASE)
_NEGATIVE_TERM = re.compile(
    r'(?:^|\s)-(?:"([^"]+)"|\u201c([^\u201d]+)\u201d|(\S+))'
)



#: Reported MIME type -> canonical extension (common document types).
_MIME_EXTENSIONS = {
    "application/pdf": "pdf",
    "text/html": "html",
    "text/plain": "txt",
    "application/json": "json",
    "application/xml": "xml",
    "text/xml": "xml",
    "application/zip": "zip",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.ms-excel": "xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
}
_EXT_ALIASES = {"jpg": "jpeg", "htm": "html", "tif": "tiff"}


def _canonical_extension(value: str) -> str:
    ext = (value or "").strip().lower().lstrip(".")
    return _EXT_ALIASES.get(ext, ext)


def reported_content_type(source: Any) -> str:
    """The content type an engine reported for a hit, if any (raw or attrs)."""
    for key in ("content_type", "content-type", "mime", "media_type"):
        value = _value(source, key)
        if value:
            return str(value)
    raw = _raw_dict(source)
    for key in ("content_type", "content-type", "mime", "media_type"):
        if raw.get(key):
            return str(raw[key])
    return ""


def _raw_dict(source: Any) -> Dict[str, Any]:
    raw = source.get("raw") if isinstance(source, dict) else getattr(source, "raw", None)
    return raw if isinstance(raw, dict) else {}


def content_type_matches_file_type(content_type: str, file_type: str) -> bool:
    """True when a reported MIME type (or bare extension) names file_type."""
    value = (content_type or "").strip().lower().split(";", 1)[0].strip()
    if not value or not file_type:
        return False
    wanted = _canonical_extension(file_type)
    if "/" not in value:
        return _canonical_extension(value) == wanted
    mime = _MIME_EXTENSIONS.get(value)
    if mime is not None:
        return _canonical_extension(mime) == wanted
    subtype = value.split("/", 1)[1].split("+", 1)[0]
    return _canonical_extension(subtype) == wanted

def _map_unquoted(text: str, pattern: re.Pattern, callback) -> str:
    """Apply a substitution to unquoted query text only."""
    chunks: List[str] = []
    cursor = 0
    for match in _QUOTED_SPAN.finditer(text):
        chunks.append(pattern.sub(callback, text[cursor:match.start()]))
        chunks.append(match.group(0))
        cursor = match.end()
    chunks.append(pattern.sub(callback, text[cursor:]))
    return "".join(chunks)


def _one_value(label: str, found: List[str]) -> Optional[str]:
    unique = list(dict.fromkeys(v for v in found if v))
    if len(unique) > 1:
        raise FilterError(f"conflicting {label} operators: {', '.join(unique)}")
    return unique[0] if unique else None


def _merge_filter(label: str, explicit: Optional[str], operator: Optional[str]) -> Optional[str]:
    if explicit and operator and explicit != operator:
        raise FilterError(
            f"query {label} operator conflicts with the structured {label} filter"
        )
    return explicit or operator


def _normalize_scope(scope: str) -> str:
    scope = scope.split("?", 1)[0].split("#", 1)[0].rstrip(".")
    host, _, path = scope.partition("/")
    normalized = normalize_domain(host)
    if not normalized or any(ch in normalized for ch in "?#@") or chr(92) in normalized:
        raise FilterError(f"invalid site: scope {scope!r}")
    segments = [part for part in path.split("/") if part]
    if any(part in (".", "..") or chr(92) in part for part in segments):
        raise FilterError(f"invalid site: path scope {scope!r}")
    safe_path = "/".join(segments)
    return normalized + (f"/{safe_path}" if safe_path else "")


def _remove_negative_terms(text: str) -> Tuple[str, Tuple[str, ...]]:
    exclusions: List[str] = []

    def take(match: re.Match[str]) -> str:
        value = (match.group(1) or match.group(2) or match.group(3) or "").strip().strip(".,;:!?()[]{}")
        if value:
            exclusions.append(" ".join(value.split()).casefold())
        return " "

    cleaned = _NEGATIVE_TERM.sub(take, text)
    return " ".join(cleaned.split()), tuple(dict.fromkeys(exclusions))


@dataclass(frozen=True)
class QueryPlan:
    original: str
    provider_query: str
    ranking_query: str
    filters: SearchFilters
    site_scopes: Tuple[str, ...] = ()
    exact_phrases: Tuple[str, ...] = ()
    excluded_terms: Tuple[str, ...] = ()
    compiled_operators: Tuple[str, ...] = ()
    intent: str = "general"

    def preserve_exclusions(self, query: str) -> str:
        """Reattach negative terms without editing any exact-phrase span."""
        cleaned, _found = _remove_negative_terms(query)
        for term in self.excluded_terms:
            pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
            chunks: List[str] = []
            cursor = 0
            for match in _QUOTED_SPAN.finditer(cleaned):
                chunks.append(pattern.sub(" ", cleaned[cursor:match.start()]))
                chunks.append(match.group(0))
                cursor = match.end()
            chunks.append(pattern.sub(" ", cleaned[cursor:]))
            cleaned = "".join(chunks)
        cleaned = " ".join(cleaned.split())
        operators = [f'-"{term}"' if " " in term else f"-{term}"
                     for term in self.excluded_terms]
        return " ".join(part for part in (cleaned, *operators) if part).strip()

    def preserve_phrases(self, query: str) -> str:
        """Ensure every user-quoted phrase remains exact in every query form."""
        present = {" ".join(phrase.split()).casefold() for phrase in quoted_phrases(query)}
        missing = [phrase for phrase in self.exact_phrases
                   if " ".join(phrase.split()).casefold() not in present]
        if missing:
            query = " ".join((query, *(f'"{phrase}"' for phrase in missing))).strip()
        return query

    def to_dict(self) -> Dict[str, Any]:
        return {
            "compiled_operators": list(self.compiled_operators),
            "site_scopes": list(self.site_scopes),
            "exact_phrases": list(self.exact_phrases),
            "excluded_terms": list(self.excluded_terms),
            "intent": self.intent,
            "strict_date_unknowns_excluded": self.filters.exclude_unknown_dates,
        }

    def verify_result(self, result: Any) -> Dict[str, Any]:
        """Return PASS/FAIL/UNKNOWN evidence for the result's explicit constraints."""
        url = _value(result, "url")
        title = _value(result, "title")
        snippet = _value(result, "snippet")
        visible = f"{title} {snippet}".casefold()
        statuses: Dict[str, Dict[str, str]] = {}

        if self.site_scopes:
            statuses["site"] = {
                "status": "PASS" if any(_matches_scope(url, s) for s in self.site_scopes) else "FAIL",
                "evidence": "result URL host/path",
            }
        if self.filters.include_domains:
            host = _hostname(url)
            statuses["include_domains"] = {
                "status": "PASS" if any(_matches_domain(host, d) for d in self.filters.include_domains) else "FAIL",
                "evidence": "result URL hostname",
            }
        if self.filters.exclude_domains:
            host = _hostname(url)
            blocked = any(_matches_domain(host, d) for d in self.filters.exclude_domains)
            statuses["exclude_domains"] = {
                "status": "FAIL" if blocked else "PASS",
                "evidence": "result URL hostname",
            }
        if self.filters.file_type:
            path = urlsplit(url).path.lower() if url else ""
            suffix_match = path.endswith("." + self.filters.file_type.lower())
            ctype = reported_content_type(result)
            mechanism = (_value(result, "file_type_evidence")
                         or _raw_dict(result).get("file_type_mechanism", ""))
            if suffix_match:
                status, evidence = "PASS", "URL suffix"
            elif ctype and content_type_matches_file_type(ctype, self.filters.file_type):
                status, evidence = "PASS", f"reported content type {ctype}"
            elif mechanism:
                status, evidence = "PASS", f"upstream engine honoured filetype: ({mechanism})"
            else:
                status, evidence = "FAIL", ("no URL suffix, reported content type, or "
                                            "native filetype evidence")
            statuses["file_type"] = {"status": status, "evidence": evidence}
        if self.filters.date_from or self.filters.date_to:
            published = _value(result, "published_at")
            evidence = _value(result, "date_evidence") or "published_at field"
            if not published:
                status = "FAIL" if self.filters.exclude_unknown_dates else "UNKNOWN"
            else:
                day = published[:10]
                try:
                    date.fromisoformat(day)
                except ValueError:
                    status = "FAIL" if self.filters.exclude_unknown_dates else "UNKNOWN"
                    evidence = "invalid published_at value"
                else:
                    status = "PASS"
                    if ((self.filters.date_from and day < self.filters.date_from)
                            or (self.filters.date_to and day > self.filters.date_to)):
                        status = "FAIL"
            statuses["date"] = {"status": status, "evidence": evidence}
        for phrase in self.exact_phrases:
            statuses[f'phrase:{phrase}'] = {
                "status": "PASS" if " ".join(phrase.split()).casefold() in " ".join(visible.split()) else "UNKNOWN",
                "evidence": "title/snippet only; full document not fetched",
            }
        tokens = term_set(visible)
        for excluded in self.excluded_terms:
            matched = (" ".join(excluded.split()) in " ".join(visible.split())
                       if " " in excluded else excluded in tokens)
            statuses[f"exclude:{excluded}"] = {
                "status": "FAIL" if matched else "UNKNOWN",
                "evidence": "term absent from a snippet is not proof of absence from the page",
            }
        values = [item["status"] for item in statuses.values()]
        overall = ("not_applicable" if not values else
                   "FAIL" if "FAIL" in values else
                   "UNKNOWN" if "UNKNOWN" in values else "PASS")
        return {"status": overall, "constraints": statuses}


def compile_query(query: str, filters: Optional[SearchFilters] = None) -> QueryPlan:
    """Parse site:, filetype:, after:, before:, quotes and negative terms."""
    filters = filters or SearchFilters()
    original = " ".join((query or "").split())
    scopes: List[str] = []
    filetypes: List[str] = []
    after_values: List[str] = []
    before_values: List[str] = []
    compiled: List[str] = []

    def take_site(match: re.Match[str]) -> str:
        scope = _normalize_scope(match.group(1))
        if scope not in scopes:
            scopes.append(scope)
        return " "

    text = _map_unquoted(original, _SITE_OPERATOR, take_site)
    if scopes:
        compiled.append("site")

    def take_filetype(match: re.Match[str]) -> str:
        value = match.group(1).strip().lower().lstrip(".").rstrip(".,;:)")
        filetypes.append(value)
        return " "

    text = _map_unquoted(text, _FILETYPE_OPERATOR, take_filetype)
    operator_filetype = _one_value("filetype", filetypes)
    if operator_filetype:
        compiled.append("filetype")

    def take_date(match: re.Match[str]) -> str:
        label, value = match.group(1).lower(), match.group(2).strip().rstrip(".,;)")
        try:
            # SearchFilters validates strict ISO format and calendar validity.
            if label == "after":
                SearchFilters.build(date_from=value)
            else:
                SearchFilters.build(date_to=value)
        except FilterError as exc:
            raise FilterError(f"invalid {label}: operator value {value!r}: {exc}") from exc
        (after_values if label == "after" else before_values).append(value)
        return " "

    text = _map_unquoted(text, _DATE_OPERATOR, take_date)
    operator_after = _one_value("after", after_values)
    operator_before = _one_value("before", before_values)
    if operator_after:
        compiled.append("after")
    if operator_before:
        compiled.append("before")

    filetype = _merge_filter("filetype", filters.file_type, operator_filetype)
    date_from = _merge_filter("date_from", filters.date_from, operator_after)
    date_to = _merge_filter("date_to", filters.date_to, operator_before)
    domains = tuple(filters.include_domains)
    if scopes and not domains:
        domains = tuple(dict.fromkeys(scope.split("/", 1)[0] for scope in scopes))
    merged = SearchFilters.build(
        date_from=date_from,
        date_to=date_to,
        include_domains=domains,
        exclude_domains=filters.exclude_domains,
        file_type=filetype,
        language=filters.language,
        region=filters.region,
        exclude_unknown_dates=filters.exclude_unknown_dates,
    )
    provider_query = " ".join(text.split())
    ranking_query, excluded = _remove_negative_terms(provider_query)
    if excluded:
        compiled.append("exclude_terms")
    phrases = tuple(quoted_phrases(provider_query))
    if phrases:
        compiled.append("exact_phrase")
    from .intent import classify_query

    intent = classify_query(ranking_query).answer_type
    return QueryPlan(
        original=original,
        provider_query=provider_query,
        ranking_query=ranking_query,
        filters=merged,
        site_scopes=tuple(scopes),
        exact_phrases=phrases,
        excluded_terms=excluded,
        compiled_operators=tuple(dict.fromkeys(compiled)),
        intent=intent,
    )


def violates_exclusions(result: Any, plan: QueryPlan) -> bool:
    """Drop only candidates that visibly violate a negative query term."""
    if not plan.excluded_terms:
        return False
    visible = f"{_value(result, 'title')} {_value(result, 'snippet')}".casefold()
    visible_norm = " ".join(visible.split())
    tokens = term_set(visible)
    for excluded in plan.excluded_terms:
        if ((" ".join(excluded.split()) in visible_norm) if " " in excluded else excluded in tokens):
            return True
    return False


def _value(item: Any, name: str) -> str:
    if isinstance(item, dict):
        return str(item.get(name) or "")
    return str(getattr(item, name, "") or "")


def _hostname(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _matches_domain(host: str, domain: str) -> bool:
    host = host.lower().rstrip(".")
    domain = normalize_domain(domain).rstrip(".")
    return bool(host and domain and (host == domain or host.endswith("." + domain)))


def _matches_scope(url: str, scope: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host, _, path = scope.partition("/")
    if not _matches_domain(parts.hostname or "", host):
        return False
    prefix = "/" + path.strip("/") if path else ""
    return not prefix or parts.path == prefix or parts.path.startswith(prefix + "/")
