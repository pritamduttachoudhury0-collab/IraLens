# -*- coding: utf-8 -*-
"""Provider mesh primitives (M1, Bet 1).

One registry describes every lane the search mesh can use; one quota-aware
router orders them per query-shape. Free-tier keys are optional accelerators:
with ZERO keys configured the mesh must still pass the Tier-A offline gates —
the keyless lanes are the floor, never the upgrade.

    Provider = { id, kind: keyless|free_tier|self_hosted|open_data,
                 capabilities: {site, date_filter, locale, verticals, pagination},
                 quota: {n, window} | None, health: circuit, cost_per_query: 0 }

Every lane is $0: official free tiers, keyless independent indexes, self-hosted
meta-search, or open data. Nothing here bypasses a provider's access controls;
a wall is reported as a wall (circuit-open, typed), never routed around.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

# --- provider kinds ---------------------------------------------------------
KIND_KEYLESS = "keyless"          # no account, no key (Bing HTML, DDG, Mojeek…)
KIND_FREE_TIER = "free_tier"      # official API with a free quota (needs a key)
KIND_SELF_HOSTED = "self_hosted"  # operator's own instance (SearXNG)
KIND_OPEN_DATA = "open_data"      # public datasets/indexes (Common Crawl, Wayback)

# --- filter-handling modes (same vocabulary as engines/base.py) -------------
NATIVE = "native"
EMULATED = "emulated"
POST = "post_filtered"
UNSUPPORTED = "unsupported"

#: General web indexes — the only engines counted by the redundancy metric
#: (">= N general engines solo >= threshold"). Verticals (Wikipedia, GitHub,
#: Crossref, arXiv, GDELT, news feeds…) never count toward redundancy: three
#: general answers agreeing is redundancy, three specialist APIs answering
#: their own verticals is not. Common Crawl is excluded too — it is a URL
#: index, not a keyword index (its honesty: URL existence, not relevance).
GENERAL_INDEXES: Tuple[str, ...] = (
    "duckduckgo", "bing", "mojeek", "searxng", "brave-web", "google-web",
    "brave", "tavily", "google-pse", "marginalia", "mwmbl", "stract",
)

#: Conservative index families. DDG mixes its own and Bing results, so it
#: cannot establish independence from Bing. SearXNG and Tavily are aggregators
#: whose upstream set is not known here. Brave API/HTML and Google PSE/HTML
#: are separate transports for the same index, never two independent sources.
INDEX_FAMILIES = {
    "bing": "bing", "duckduckgo": "bing", "mojeek": "mojeek",
    "marginalia": "marginalia", "mwmbl": "mwmbl", "stract": "stract",
    "brave": "brave", "brave-web": "brave", "google-pse": "google",
    "google-web": "google",
}


def is_general_index(engine_id: str) -> bool:
    return engine_id in GENERAL_INDEXES


def index_family(engine_id: str) -> str:
    return INDEX_FAMILIES.get(engine_id, "")


@dataclass(frozen=True)
class ProviderCapabilities:
    """What the provider's SERVER can do for a query, honestly labeled.

    `site` is the C-2 axis: `native` means the provider's own index restricts
    results to the domain (an API parameter such as Google PSE `siteSearch` or
    Common Crawl `url=`/`matchType=domain`). A `site:` operator placed in the
    query text is `emulated` under this taxonomy even when the engine honors
    it server-side — the request cannot prove the restriction structurally.
    """

    site: str = UNSUPPORTED
    date_filter: str = UNSUPPORTED
    locale: str = UNSUPPORTED
    verticals: Tuple[str, ...] = ()
    pagination: bool = False

    def to_dict(self) -> Dict[str, object]:
        return {
            "site": self.site, "date_filter": self.date_filter,
            "locale": self.locale, "verticals": list(self.verticals),
            "pagination": self.pagination,
        }


@dataclass(frozen=True)
class QuotaSpec:
    """A free-tier spend budget. `window` is the reset period."""

    n: int
    window: str = "month"          # "day" | "month"
    label: str = ""

    def window_seconds(self) -> int:
        return 86400 if self.window == "day" else 30 * 86400

    def to_dict(self) -> Dict[str, object]:
        return {"n": self.n, "window": self.window, "label": self.label}


@dataclass(frozen=True)
class ProviderSpec:
    """Static description of one mesh lane. Health lives in the circuit."""

    id: str
    kind: str
    capabilities: ProviderCapabilities = field(default_factory=ProviderCapabilities)
    quota: Optional[QuotaSpec] = None
    cost_per_query: float = 0.0
    #: counts toward the redundancy metric (general web indexes only)
    general: bool = True
    requires_key: bool = False
    #: reserved by the router for hard query-shapes only (site:, non-English,
    #: long-tail) — the small daily free quota of a quality equalizer is not
    #: spent on easy queries.
    reserved_for_hard_queries: bool = False
    index_family: str = ""

    def __post_init__(self) -> None:
        if not self.index_family:
            object.__setattr__(self, "index_family", index_family(self.id))

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.id, "kind": self.kind,
            "capabilities": self.capabilities.to_dict(),
            "quota": self.quota.to_dict() if self.quota else None,
            "cost_per_query": self.cost_per_query,
            "general": self.general,
            "requires_key": self.requires_key,
            "reserved_for_hard_queries": self.reserved_for_hard_queries,
            "index_family": self.index_family,
        }


@dataclass(frozen=True)
class QueryShape:
    """What kind of query this is, from the router's point of view.

    `hard` shapes (site-restricted, non-English, long-tail) are where the
    reserved quality-equalizer lane (Google PSE) earns its daily quota.
    """

    site: bool = False
    non_english: bool = False
    long_tail: bool = False
    date_filter: bool = False
    words: int = 0

    @property
    def hard(self) -> bool:
        return self.site or self.non_english or self.long_tail

    @property
    def key(self) -> str:
        if self.site:
            return "site"
        if self.non_english:
            return "non_english"
        if self.long_tail:
            return "long_tail"
        if self.date_filter:
            return "date"
        return "general"

    @classmethod
    def from_query(cls, query: str, *, include_domains: Tuple[str, ...] = (),
                   date_from: str = "", date_to: str = "",
                   language: str = "") -> "QueryShape":
        words = [w for w in query.split() if w.strip(":")]
        site = bool(include_domains) or "site:" in query.lower()
        non_english = bool(language) and not language.lower().startswith("en")
        return cls(
            site=site,
            non_english=non_english,
            long_tail=len(words) >= 8,
            date_filter=bool(date_from or date_to),
            words=len(words),
        )
