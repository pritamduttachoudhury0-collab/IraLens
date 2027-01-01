# -*- coding: utf-8 -*-
"""Every tunable limit, weight, threshold and TTL of the search, reliability,
and research layers — in one typed place.

Values come from the existing config system (`config.yaml` keys or
`IRALENS_<KEY>` environment variables) and fall back to the defaults below. No
other module hardcodes these numbers. Each default is justified in
DECISIONS.md.
"""

from __future__ import annotations

import math
from dataclasses import MISSING, dataclass, field, fields
from typing import Any, Dict, Tuple

from .handoff import DEFAULT_HANDOFF_MODE, normalize_handoff_mode
from .reliability import HOST_RATE_LIMITER
from .provider_policy import (
    DEFAULT_PROVIDER_CONCURRENCY, DEFAULT_PROVIDER_INTERVALS,
    DEFAULT_PROVIDER_RETRIES, DEFAULT_PROVIDER_TIMEOUTS, policy_mapping,
)

DEFAULT_AUTHORITY: Dict[str, float] = {
    ".gov": 0.9, ".gov.in": 0.9, ".nic.in": 0.9,
    ".edu": 0.85, ".ac.in": 0.85, ".org": 0.6,
}

#: Public SearXNG instances are intentionally not bundled as defaults: their
#: owners' terms, uptime, and privacy policies vary. Configure a private
#: instance explicitly with IRALENS_SEARXNG_INSTANCES.
DEFAULT_SEARXNG_INSTANCES: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ChallengeSettings:
    handoff: str = DEFAULT_HANDOFF_MODE
    handoff_timeout_seconds: float = 900.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "handoff", normalize_handoff_mode(self.handoff))


@dataclass(frozen=True)
class Settings:
    # --- engines / fallback ------------------------------------------------
    # Keep the no-key defaults to lanes with recent successful canary
    # captures: Bing and Mwmbl, plus Wikipedia as a supplemental source. The
    # public HTML lanes (Brave, Marginalia, DuckDuckGo) remain configurable,
    # but repeated CI captures saw rate limits, timeouts or CAPTCHA walls, so
    # they must not be presented as dependable defaults. The optional semantic
    # bridge runs last. Stract's public service is retired.
    # P6 fan-out breadth: mojeek + marginalia are keyless lanes on distinct
    # hosts, so concurrent queries spread across more upstream hosts instead
    # of serialising behind the single bing lane. Per-host pacing is
    # unchanged (provider_policy intervals/concurrency); throughput itself
    # is [LIVE-ONLY] and is not claimed fixed by this change alone.
    search_engines: Tuple[str, ...] = ("bing", "mwmbl", "mojeek", "marginalia",
                                       "wikipedia", "semantic-search")
    search_min_engines: int = 2            # minimum result-producing providers before quality-based stopping
    search_max_results: int = 8
    search_timeout_seconds: float = 45.0  # global provider-chain ceiling; fair slices share it
    search_provider_timeouts: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_PROVIDER_TIMEOUTS))
    search_provider_min_intervals: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_PROVIDER_INTERVALS))
    search_provider_concurrency: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_PROVIDER_CONCURRENCY))
    search_provider_retries: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_PROVIDER_RETRIES))
    search_max_query_chars: int = 400      # longer queries are rejected
    #: Stop reformulating after the answerability/coverage gate is satisfied.
    #: If the first SERP is weak or short, the next query form is tried.
    search_adaptive_queries: bool = True
    #: Add an official keyless specialist API only when query intent matches it.
    search_specialist_engines: bool = True
    # --- searxng instance rotation ---------------------------------
    searxng_instances: Tuple[str, ...] = DEFAULT_SEARXNG_INSTANCES
    searxng_cooldown_seconds: float = 600.0   # a failed instance is skipped this long
    searxng_timeout_seconds: int = 20         # per-instance request budget
    # --- resource management -----------------------------------------------
    search_max_concurrent: int = 20        # simultaneous searches on the shared engine (target 20+)
    search_per_site_concurrent: int = 3    # polite per-site limit to protect upstream backends
    web_host_min_interval_seconds: float = 0.25  # minimum gap between requests to one host
    web_host_max_interval_seconds: float = 5.0   # ceiling for a server's Retry-After
    search_acquire_timeout_seconds: int = 15
    search_parallel_queries: bool = True   # used when adaptive query planning is disabled
    # --- page reading --------------------------------------------------------
    read_max_bytes: int = 5 * 1024 * 1024        # general response cap
    read_pdf_max_bytes: int = 20 * 1024 * 1024  # only PDF MIME/paths; same time deadline
    read_total_timeout_seconds: int = 60         # overall deadline per read (slow-drip guard)
    # Local-first reading: direct fetch + stdlib extraction is the
    # default; the remote reader (r.jina.ai) is OFF and opt-in only.
    read_remote_reader_enabled: bool = False
    # --- human verification -------------------------------------------------
    challenge_handoff: str = DEFAULT_HANDOFF_MODE  # ask (on) | off; never automatic
    challenge_handoff_timeout_seconds: float = 900.0  # 15 minutes, 0 = immediate
    # --- ranking ------------------------------------------------------------
    weight_relevance: float = 0.4
    weight_authority: float = 0.2
    weight_freshness: float = 0.2
    weight_agreement: float = 0.2
    freshness_half_life_days: float = 365.0
    neutral_freshness: float = 0.5         # used when a result has no date
    # --- recent news ---------------------------------------------------------
    #: News questions decay much faster than evergreen ones: a 30-day-old
    #: article is stale for "latest news", while a 365-day half-life made every
    #: dated page look equally fresh. This half-life applies only when the
    #: query is classified as news/current-event.
    news_freshness_half_life_days: float = 7.0
    #: Route the keyless news-discovery feeds (Bing News RSS, Google News RSS)
    #: and GDELT for news-shaped queries. They return publisher publication
    #: dates the general SERP engines do not.
    news_engines_enabled: bool = True
    #: Read curated publisher feeds directly for news queries. This is the lane
    #: that reaches local and regional outlets (e.g. Assam / Northeast India)
    #: that global news indexes surface late or never.
    news_publisher_feeds_enabled: bool = True
    #: Use publisher sitemaps for archive-shaped questions ("in 2019",
    #: "between 2019 and 2021"). Every rolling news index is recent-only, so
    #: without this lane a historical news question has no source at all.
    news_archive_enabled: bool = True
    #: Build story clusters, an event timeline and trend signals for news
    #: queries, so the caller gets "one story, eight outlets" instead of eight
    #: near-identical links.
    news_events_enabled: bool = True
    #: Lookback window for trend (coverage-velocity) signals, in days.
    news_trend_window_days: int = 2
    #: Read the top publisher pages to corroborate the feed's publication date
    #: against the page's own metadata before presenting a result as fresh.
    news_verify_dates: bool = True
    #: Per-lane deadline (seconds) for news sub-lanes: a lane checks the
    #: remaining budget before starting work and caps every fetch by what is
    #: left of this, so one slow feed/sitemap cannot dominate news latency.
    news_lane_timeout_seconds: float = 6.0
    #: GDELT on the default news path. It contributed nothing in live
    #: measurements (always skipped/budget-exhausted) while consuming the
    #: most time, so it is opt-in; the engine remains implemented and an
    #: explicitly requested gdelt still runs.
    news_gdelt_enabled: bool = False
    #: How many top news candidates to read for date/topic verification.
    news_verify_top_n: int = 4
    #: News ranking weight profile. For a news question, recency is part of
    #: relevance, so freshness carries far more weight than for an evergreen
    #: query (0.35 vs 0.20) and decays on the short news half-life. Publisher
    #: credibility (source_quality) replaces most of the domain-suffix
    #: authority signal, and cross-engine agreement matters less because news
    #: feeds surface distinct articles. The relevance gate still runs on PURE
    #: relevance, so a fresh but off-topic page can never be rescued by recency.
    #: These weights sum to 1.0 and apply only to news-classified queries.
    news_weight_relevance: float = 0.40
    news_weight_freshness: float = 0.35
    news_weight_authority: float = 0.08
    news_weight_agreement: float = 0.07
    #: Weight of the source-credibility factor in news ranking (the fifth
    #: factor). Bounded so an established/primary publisher settles a near-tie
    #: but never outranks a clearly more relevant article.
    news_source_quality_weight: float = 0.10
    #: Relevance below which freshness is not allowed to lift a result.
    #: Without this, a dated but unrelated page outranks an undated
    #: relevant one: freshness decays toward 1.0 for anything published
    #: today, so recency was silently compensating for failed relevance.
    relevance_gate_floor: float = 0.30
    #: Opt-in cross-encoder reranking (P8). Disabled by default: when the
    #: sentence-transformers extra or its model weights are unavailable the
    #: search proceeds unrere ranked and the response's filters.report says
    #: so under "rerank" — never a silent no-op. Precision/latency of the
    #: real model are [LIVE-ONLY] measurements (see BENCHMARKS.md).
    search_rerank_enabled: bool = False
    search_rerank_weight: float = 0.25    # blend weight vs the base score
    search_rerank_candidates: int = 20    # top-N results the reranker sees
    search_rerank_model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    authority_weights: Dict[str, float] = field(default_factory=lambda: dict(DEFAULT_AUTHORITY))
    default_authority: float = 0.5
    # --- dedup ----------------------------------------------------------------
    dedup_title_similarity: float = 0.85
    # --- reformulation --------------------------------------------------------
    reformulate_max_queries: int = 3
    # --- reliability -----------------------------------------------------------
    retry_max_attempts: int = 3
    retry_base_delay_seconds: float = 1.0
    retry_max_delay_seconds: float = 8.0
    # --- circuit breaker (persistent across CLI/API process restarts) ---------
    breaker_failure_threshold: int = 3     # consecutive failures before an engine is skipped
    breaker_cooldown_seconds: float = 300.0
    breaker_block_cooldown_seconds: float = 900.0  # CAPTCHA / 429: stop retrying promptly
    # --- optional emergency paid search fallback -----------------------------
    backup_search_provider: str = ""       # brave | serper | tavily; disabled by default
    backup_search_api_key: str = ""        # never returned by doctor/config output
    backup_search_timeout_seconds: int = 15
    #: Optional quality gate: call the configured paid backup if a completed
    #: keyless search still has low answer coverage. Off unless the operator
    #: explicitly enables quality-based paid fallback.
    search_paid_fallback_on_low_coverage: bool = False
    # --- provider mesh (M1): free-tier lanes are optional accelerators -------
    # With ZERO keys configured the mesh is inert and the Tier-A keyless path
    # is exactly what it was. Keys are read from config or IRALENS_<KEY> env;
    # they are never printed by doctor/config output.
    search_mesh_enabled: bool = True       # quota-aware routing + site: lanes
    brave_api_key: str = ""                # Brave Search API free tier (~2k/mo)
    tavily_api_key: str = ""               # Tavily free tier (~1k/mo)
    google_pse_api_key: str = ""           # Google Programmable Search (~100/day)
    google_pse_cx: str = ""                # the PSE engine id (not secret)
    common_crawl_index: str = ""           # "" = newest from collinfo.json
    #: Read path (R-4): when a page is gone, ask the Wayback Machine for a
    #: snapshot before reporting page_unavailable. Snapshots are always
    #: reported as archive reads, never as the live page.
    wayback_fallback_enabled: bool = True
    # --- local OCR for scanned PDFs (system tools are optional) ---------------
    # Try local OCR on scans by default when both host tools exist. No cloud OCR;
    # missing tools produce a typed, actionable error. Opt out with the env key.
    pdf_ocr_enabled: bool = True
    pdf_ocr_max_pages: int = 5
    pdf_ocr_language: str = "eng"
    # --- caching ---------------------------------------------------------------
    cache_enabled: bool = True
    cache_search_ttl_seconds: int = 300   # short-term answer cache (5 minutes)
    cache_page_ttl_seconds: int = 3600
    # --- research --------------------------------------------------------------
    research_max_rounds: int = 3
    research_max_queries: int = 12
    research_min_sources: int = 3
    research_coverage_threshold: float = 0.7
    research_read_top_n: int = 3           # pages read (not just snippets) per round
    research_page_chars: int = 4000        # page text kept in the replay trace
    evidence_weight_relevance: float = 0.5
    evidence_weight_quality: float = 0.3
    evidence_weight_recency: float = 0.2
    injection_penalty: float = 0.2         # subtracted from a source score when flagged
    claim_subject_similarity: float = 0.5  # Jaccard to cluster claims into one statement
    contradiction_similarity: float = 0.6  # Jaccard needed before two claims are compared
    confidence_base: float = 0.3
    confidence_per_domain: float = 0.2
    contested_penalty: float = 0.3

    def __post_init__(self) -> None:
        try:
            object.__setattr__(self, "challenge_handoff", normalize_handoff_mode(self.challenge_handoff))
        except ValueError as exc:
            raise ValueError("challenge.handoff must be off, ask, or on") from exc
        if not math.isfinite(self.challenge_handoff_timeout_seconds) or self.challenge_handoff_timeout_seconds < 0:
            raise ValueError("challenge.handoff_timeout_seconds must be finite and non-negative")
        try:
            search_timeout = float(self.search_timeout_seconds)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("search_timeout_seconds must be finite and positive") from None
        if not math.isfinite(search_timeout) or search_timeout <= 0:
            raise ValueError("search_timeout_seconds must be finite and positive")
        object.__setattr__(self, "search_timeout_seconds", search_timeout)
        try:
            lane_timeout = float(self.news_lane_timeout_seconds)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("news_lane_timeout_seconds must be finite and positive") from None
        if not math.isfinite(lane_timeout) or lane_timeout <= 0:
            raise ValueError("news_lane_timeout_seconds must be finite and positive")
        object.__setattr__(self, "news_lane_timeout_seconds", lane_timeout)
        try:
            rerank_weight = float(self.search_rerank_weight)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("search_rerank_weight must be between 0 and 1") from None
        if not math.isfinite(rerank_weight) or not 0.0 <= rerank_weight <= 1.0:
            raise ValueError("search_rerank_weight must be between 0 and 1")
        object.__setattr__(self, "search_rerank_weight", rerank_weight)
        try:
            rerank_candidates = int(self.search_rerank_candidates)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("search_rerank_candidates must be a positive integer") from None
        if rerank_candidates < 1:
            raise ValueError("search_rerank_candidates must be a positive integer")
        object.__setattr__(self, "search_rerank_candidates", rerank_candidates)
        for name, defaults, integer in (
            ("search_provider_timeouts", DEFAULT_PROVIDER_TIMEOUTS, False),
            ("search_provider_min_intervals", DEFAULT_PROVIDER_INTERVALS, False),
            ("search_provider_concurrency", DEFAULT_PROVIDER_CONCURRENCY, True),
            ("search_provider_retries", DEFAULT_PROVIDER_RETRIES, True),
        ):
            object.__setattr__(self, name, policy_mapping(getattr(self, name), defaults, integer=integer))
        # The polite per-host pacing is process-wide, so it is configured
        # from the settings that are actually in force.
        HOST_RATE_LIMITER.min_interval = max(0.0, float(self.web_host_min_interval_seconds))
        HOST_RATE_LIMITER.default_min_interval = HOST_RATE_LIMITER.min_interval
        HOST_RATE_LIMITER.max_cooldown = max(0.0, float(self.web_host_max_interval_seconds))

    @property
    def challenge(self) -> ChallengeSettings:
        return ChallengeSettings(self.challenge_handoff, self.challenge_handoff_timeout_seconds)

    @classmethod
    def from_config(cls, config: Any = None) -> "Settings":
        values: Dict[str, Any] = {}
        for f in fields(cls):
            default = f.default_factory() if f.default_factory is not MISSING else f.default
            key = f.name.replace("challenge_", "challenge.", 1) if f.name.startswith("challenge_") else f.name
            missing = object()
            raw = config.get(key, missing) if config is not None else missing
            if raw is missing and config is not None and key.startswith("challenge."):
                raw = config.get(f.name, missing)
            if raw is missing:
                raw = default
            values[f.name] = _coerce(raw, default)
        return cls(**values)


def _coerce(raw: Any, default: Any) -> Any:
    if isinstance(default, dict):
        if "marginalia" in default:
            integer = all(isinstance(v, int) and not isinstance(v, bool) for v in default.values())
            return policy_mapping(raw, default, integer=integer)
        if isinstance(raw, dict):
            return {str(k): float(v) for k, v in raw.items()}
        return dict(default)
    if isinstance(default, tuple):
        if isinstance(raw, str):
            return tuple(part.strip() for part in raw.split(",") if part.strip())
        return tuple(raw) if raw else default
    if isinstance(default, bool):
        if isinstance(raw, str):
            return raw.strip().lower() in ("1", "true", "yes", "on")
        return bool(raw)
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    return raw
