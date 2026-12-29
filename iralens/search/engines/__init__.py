# -*- coding: utf-8 -*-
"""Registry of search backends. Engine name -> backend instance."""

from __future__ import annotations

from typing import Dict

from .base import SearchBackend
from .arxiv import ArxivBackend
from .bing import BingBackend
from .brave_web import BraveWebBackend
from .crossref import CrossrefBackend
from .duckduckgo import DuckDuckGoBackend
from .github import GitHubSearchBackend
from .google_web import GoogleWebBackend
from .gdelt import GdeltBackend
from .exa import ExaBackend
from .mojeek import MojeekBackend
from .news_rss import BingNewsBackend, GoogleNewsBackend
from .publisher_feeds import PublisherFeedsBackend
from .sitemaps import SitemapsBackend
from .paid_backup import PaidSearchBackupBackend
from .searxng import SearxngBackend
from .stackexchange import StackExchangeBackend
from .wikipedia import WikipediaBackend
from ..local_index import _DEFAULT_MAX_DOCUMENTS, LocalIndexBackend

#: Legacy names from the IraLens `search(backend=...)` API map to chains.
LEGACY_ALIASES: Dict[str, tuple] = {
    "semantic-search": ("semantic-search",),
    # "browser-search" keeps its historical meaning: the public HTML search
    # endpoints. SearXNG is inserted only when the operator configured an
    # instance; no third-party public SearXNG host is used by default.
    "browser-search": ("duckduckgo", "bing"),
}


def build_backends(local_index_max_documents: int = _DEFAULT_MAX_DOCUMENTS) -> Dict[str, SearchBackend]:
    # Mojeek and Google public HTML remain explicit opt-ins; Brave public
    # HTML is an independent keyless default lane, separate from the keyed API.
    backends = (ExaBackend(), DuckDuckGoBackend(), SearxngBackend(), BingBackend(),
                BraveWebBackend(), GoogleWebBackend(),
                WikipediaBackend(), PaidSearchBackupBackend(), MojeekBackend(),
                CrossrefBackend(), ArxivBackend(), StackExchangeBackend(),
                GitHubSearchBackend(), GdeltBackend(),
                BingNewsBackend(), GoogleNewsBackend(),
                PublisherFeedsBackend(), SitemapsBackend(),
                LocalIndexBackend(max_documents=local_index_max_documents))
    merged: Dict[str, SearchBackend] = {b.name: b for b in backends}
    # Provider-mesh lanes (M1): free-tier APIs (optional keys), keyless
    # independent indexes, and the Common Crawl URL index. They join a chain
    # only when configured or when the query-shape calls for them — zero keys
    # configured must leave the Tier-A path untouched.
    from ..providers.adapters import build_mesh_backends
    merged.update(build_mesh_backends())
    return merged


__all__ = ["SearchBackend", "build_backends", "LEGACY_ALIASES"]
