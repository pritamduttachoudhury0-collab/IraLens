# -*- coding: utf-8 -*-
"""URL canonicalization for deduplication and provenance.

Two URLs are the same *page* for dedup when their canonical forms match. The
rules are conservative: we drop only tracking parameters and fragments and
normalize scheme, host case, `www.`, and trailing slashes. Path case and
other query parameters are kept, because they can change the page.
"""

from __future__ import annotations

import urllib.parse
from typing import Optional

TRACKING_PARAMS = frozenset({
    "fbclid", "gclid", "gclsrc", "dclid", "msclkid", "yclid", "igshid",
    "mc_cid", "mc_eid", "ref_src", "ref", "spm", "_ga", "_hsenc", "_hsmi",
})


def is_tracking_param(name: str) -> bool:
    low = name.lower()
    return low.startswith("utm_") or low in TRACKING_PARAMS


_TEST_HOST_LABELS = ("uat", "staging", "stage", "dev", "test", "qa", "sandbox")


def unwrap_wrapper(url: str) -> str:
    """Return the canonical target behind a known URL wrapper (D8).

    ``translate.google.com/translate?u=<encoded>`` and ``r.jina.ai/<url>``
    wrappers must not be ranked or cited as if they were the source.
    """
    if not url:
        return url
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    if host.endswith("translate.google.com") or host == "translate.google.co.in":
        qs = urllib.parse.parse_qs(parts.query)
        for key in ("u", "url", "q"):
            for value in qs.get(key, []):
                if value.startswith(("http://", "https://")):
                    return value
    if host == "msn.com" or host.endswith(".msn.com"):
        # MSN wrapper links sometimes carry the publisher URL in a query
        # parameter; when they do, that written target is the source to cite.
        # (news_rss.decode_msn_url mirrors this for feed hits and adds the
        # network resolution step for links without a written target.)
        qs = urllib.parse.parse_qs(parts.query)
        for key in ("url", "u", "target", "link"):
            for value in qs.get(key, []):
                if value.startswith(("http://", "https://")):
                    return value
    if host == "r.jina.ai":
        inner = urllib.parse.urlunsplit(("", "", parts.path.lstrip("/"), parts.query, ""))
        if inner.startswith(("http://", "https://")):
            return inner
        stripped = url.split("r.jina.ai/", 1)
        if len(stripped) == 2 and stripped[1].startswith(("http://", "https://")):
            return stripped[1]
    return url


def is_test_host(url: str) -> bool:
    """True for test/staging/dev hosts, localhost, or a bare IP host (D8)."""
    if not url:
        return False
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if host in ("localhost",) or host.endswith(".local"):
        return True
    labels = host.split(".")
    if labels and labels[0] in _TEST_HOST_LABELS:
        return True
    try:
        import ipaddress
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def canonical_url(url: str) -> Optional[str]:
    """Return the dedup key for an http(s) URL, or None if it is not web-like."""
    if not url:
        return None
    url = unwrap_wrapper(url)
    try:
        parts = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    port = parts.port
    netloc = host if port in (None, 80, 443) else f"{host}:{port}"
    query = [
        (k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not is_tracking_param(k)
    ]
    query.sort()
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urllib.parse.urlunsplit(("https", netloc, path, urllib.parse.urlencode(query), ""))


def registrable_host(url: str) -> str:
    """Last two labels of the host ('news.bbc.co.uk' -> 'co.uk'-aware check is not
    attempted; this is used only to group near-duplicates conservatively)."""
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    labels = host.split(".")
    return ".".join(labels[-2:]) if len(labels) >= 2 else host


def domain_of(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def scope_matches(url: str, scope: str) -> bool:
    """True if *url* is inside the *scope* (``host`` or ``host/path``)."""
    import urllib.parse

    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return False
    host = (parts.hostname or "").lower().removeprefix("www.")
    scope = (scope or "").lower().strip().removeprefix("www.")
    if not host or not scope:
        return False
    scope_host, _, scope_path = scope.partition("/")
    if not (host == scope_host or host.endswith("." + scope_host)):
        return False
    if not scope_path:
        return True
    path = (parts.path or "/").lower()
    return path == "/" + scope_path or path.startswith("/" + scope_path.rstrip("/") + "/")


def domain_matches(host: str, domain: str) -> bool:
    """True if host equals domain or is a subdomain of it."""
    return host == domain or host.endswith("." + domain)
