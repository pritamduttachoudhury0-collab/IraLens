# -*- coding: utf-8 -*-
"""Mesh adapters: one SearchBackend per lane, plus the catalog of specs.

Every lane here is $0 — official free tiers (Brave, Tavily, Google PSE),
keyless independent indexes (Marginalia, Mwmbl, Stract), open data (Common
Crawl, Wayback CDX) — alongside the existing keyless HTML lanes (Bing,
DuckDuckGo, Mojeek) and self-hosted SearXNG, which are described here too so
the registry is one complete catalog.

Adapters subclass the existing ``SearchBackend`` contract and keep its
honesty rules: filter handling is declared (native / emulated / post /
unsupported), failures are typed, nothing writes to cache or session state.
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..base import (
    EMULATED,
    KIND_FREE_TIER,
    KIND_KEYLESS,
    KIND_OPEN_DATA,
    KIND_SELF_HOSTED,
    NATIVE,
    POST,
    ProviderCapabilities,
    ProviderSpec,
    QuotaSpec,
)

# --- existing keyless lanes (described here; backends live in engines/) ----
SPEC_DUCKDUCKGO = ProviderSpec(
    id="duckduckgo", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      locale=NATIVE, pagination=False),
)
SPEC_BING = ProviderSpec(
    id="bing", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      locale=NATIVE, pagination=True),
)
SPEC_BRAVE_WEB = ProviderSpec(
    id="brave-web", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      locale=NATIVE, pagination=True),
)
SPEC_GOOGLE_WEB = ProviderSpec(
    id="google-web", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      locale=NATIVE, pagination=True),
)
SPEC_MOJEEK = ProviderSpec(
    id="mojeek", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      locale=NATIVE, pagination=False),
)
SPEC_SEARXNG = ProviderSpec(
    id="searxng", kind=KIND_SELF_HOSTED,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=NATIVE,
                                      locale=NATIVE, pagination=True),
)

# --- free-tier API lanes (optional accelerators; zero keys still works) ----
SPEC_BRAVE = ProviderSpec(
    id="brave", kind=KIND_FREE_TIER, requires_key=True,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      locale=NATIVE, pagination=True),
    quota=QuotaSpec(n=2000, window="month", label="Brave Search API free tier"),
)
SPEC_TAVILY = ProviderSpec(
    id="tavily", kind=KIND_FREE_TIER, requires_key=True,
    capabilities=ProviderCapabilities(site=NATIVE, date_filter=POST,
                                      locale=POST, verticals=("research",),
                                      pagination=False),
    quota=QuotaSpec(n=1000, window="month", label="Tavily free tier"),
)
SPEC_GOOGLE_PSE = ProviderSpec(
    id="google-pse", kind=KIND_FREE_TIER, requires_key=True,
    reserved_for_hard_queries=True,
    capabilities=ProviderCapabilities(site=NATIVE, date_filter=NATIVE,
                                      locale=NATIVE, pagination=True),
    quota=QuotaSpec(n=100, window="day", label="Google Programmable Search free tier"),
)

# --- keyless independent indexes (true index diversity) --------------------
SPEC_MARGINALIA = ProviderSpec(
    id="marginalia", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      verticals=("indie-web",), pagination=True),
)
SPEC_MWMBL = ProviderSpec(
    id="mwmbl", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      pagination=False),
)
SPEC_STRACT = ProviderSpec(
    id="stract", kind=KIND_KEYLESS,
    capabilities=ProviderCapabilities(site=EMULATED, date_filter=POST,
                                      pagination=False),
)

# --- open data lanes --------------------------------------------------------
SPEC_COMMON_CRAWL = ProviderSpec(
    id="common-crawl", kind=KIND_OPEN_DATA, general=False,
    capabilities=ProviderCapabilities(site=NATIVE, date_filter=POST,
                                      verticals=("url-existence", "site"),
                                      pagination=True),
)
SPEC_WAYBACK = ProviderSpec(
    id="wayback", kind=KIND_OPEN_DATA, general=False,
    capabilities=ProviderCapabilities(verticals=("archive",)),
)

#: The full mesh catalog. Registry order is the deterministic tie-break.
SPECS: List[ProviderSpec] = [
    SPEC_DUCKDUCKGO, SPEC_BING, SPEC_BRAVE_WEB, SPEC_GOOGLE_WEB, SPEC_MOJEEK, SPEC_SEARXNG,
    SPEC_BRAVE, SPEC_TAVILY, SPEC_GOOGLE_PSE,
    SPEC_MARGINALIA, SPEC_MWMBL, SPEC_STRACT,
    SPEC_COMMON_CRAWL, SPEC_WAYBACK,
]


def build_mesh_backends() -> Dict[str, Any]:
    """id -> SearchBackend for the lanes implemented in this package."""
    from .brave import BraveBackend
    from .common_crawl import CommonCrawlBackend
    from .google_pse import GooglePseBackend
    from .marginalia import MarginaliaBackend
    from .mwmbl import MwmblBackend
    from .stract import StractBackend
    from .tavily import TavilyBackend
    from ...engines.brave_web import BraveWebBackend
    from ...engines.google_web import GoogleWebBackend

    backends = (BraveWebBackend(), GoogleWebBackend(), BraveBackend(), TavilyBackend(), GooglePseBackend(),
                MarginaliaBackend(), MwmblBackend(), StractBackend(),
                CommonCrawlBackend())
    return {b.name: b for b in backends}
