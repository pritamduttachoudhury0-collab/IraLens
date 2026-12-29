# -*- coding: utf-8 -*-
"""Unified search orchestrator.

Pipeline for one request:
  validate -> cache lookup -> reformulate -> per query: fallback chain
  -> post-filter -> sanitize + security scan -> dedup -> rank -> cache store

`SearchEngine` holds no per-request state, so one instance can serve many
requests. It is shared through `IraLens`. Concurrency is capped by
`ConcurrencyGate` (Settings.search_max_concurrent).
"""

from __future__ import annotations

import time
from datetime import date
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence

from .. import content_guard
from ..cache import ResponseCache
import re
from ..config import state_dir
from ..provider_policy import BUDGET_PROVIDER, BUDGET_SEARCH, KIND_BUDGET_EXHAUSTED
from ..reliability import CircuitBreaker, ConcurrencyGate, PerSiteConcurrencyGate, PersistentCircuitBreaker, ProviderPacer, RetryPolicy, failure_kind
from ..security import normalize_public_http_url
from ..settings import Settings
from .coverage import assess_coverage
from .dedup import dedup
from .engines import LEGACY_ALIASES, build_backends
from .engines.base import SearchBackend
from .fallback import run_chain
from .intent import classify_query, intent_multiplier, specialist_search_engines
from .news import detect_news_intent, source_quality
from .querytext import sanitize_query, term_set
from .queryplan import compile_query, violates_exclusions
from .ranking import (
    authority, combine, freshness, relevance, relevance_gate, today_utc,
)
from ..model import Artifact
from .reformulate import DEFAULT_SYNONYMS
from .reformulate import reformulate as _reformulate
from .schema import EngineOutcome, FilterError, RankedResult, SearchFilters, SearchHit, SearchOptions, SearchResponse
from .freshness_extract import extract_date
from .urls import (canonical_url, domain_matches, domain_of, is_test_host,
                    scope_matches, unwrap_wrapper)

#: Demotion applied to the relevance factor of groups whose hits carry a
#: prompt-injection security flag. Flagged results are still returned —
#: never silently dropped — but they must not outrank clean content.
_FLAGGED_RELEVANCE_FACTOR = 0.5
#: A successfully read article that fails the news topic check is not evidence
#: for the requested story. Keep it visible, but demote it and remove any
#: freshness bonus so a date cannot rescue a verified off-topic page.
_NEWS_TOPIC_MISMATCH_FACTOR = 0.05

_CACHE_NS = "search.v3"


def _budget_diagnostics(seconds: float, started: float, outcomes: List[Any]) -> Dict[str, Any]:
    return {
        "timeout_seconds": seconds,
        "elapsed_seconds": round(max(0.0, time.monotonic() - started), 4),
        "exhausted": any(o.kind == KIND_BUDGET_EXHAUSTED and getattr(o, "budget_scope", "") in ("", BUDGET_SEARCH)
                         for o in outcomes),
        "provider_slices_exhausted": sorted({o.engine for o in outcomes
                                             if o.kind == KIND_BUDGET_EXHAUSTED
                                             and getattr(o, "budget_scope", "") == BUDGET_PROVIDER}),
    }


def provider_contributions(outcomes: List[Any], results: List[RankedResult],
                           readiness: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Separate attempted calls, raw hits and final exclusive/shared results.

    A backend can return many raw hits yet contribute zero final results. A
    skipped circuit is not an attempt. This is per response, not a live
    quality claim; benchmark labels are scored separately.
    """
    from .providers.base import index_family
    names = list(dict.fromkeys([*(readiness or {}), *(o.engine for o in outcomes)]))
    report: Dict[str, Any] = {}
    for name in names:
        own = [o for o in outcomes if o.engine == name]
        attempts = [o for o in own if o.status in ("results", "empty", "failed") or o.attempts > 0]
        latencies = [o.latency_seconds for o in own if o.latency_seconds is not None]
        returned = [r for r in results if name in r.engines]
        report[name] = {
            "index_family": index_family(name),
            "configured": bool((readiness or {}).get(name, {}).get("available", True)),
            "attempted_queries": sum(o.attempts > 0 for o in attempts),
            "attempts": sum(max(0, o.attempts) for o in attempts),
            "queries_with_results": sum(o.status == "results" for o in own),
            "empty": sum(o.status == "empty" for o in own),
            "failed": sum(o.status == "failed" for o in own),
            "skipped": sum(o.status == "skipped" for o in own),
            "raw_hits": sum(o.count for o in own if o.status == "results"),
            "returned_results": len(returned),
            "exclusive_results": sum(len(r.engines) == 1 for r in returned),
            "shared_results": sum(len(r.engines) > 1 for r in returned),
            "last_kind": own[-1].kind if own else "not_attempted",
            "latency_seconds": round(sum(latencies), 4) if latencies else None,
        }
    return report


class SearchEngine:
    def __init__(
        self,
        settings: Settings,
        *,
        backends: Optional[Dict[str, SearchBackend]] = None,
        cache: Optional[ResponseCache] = None,
        gate: Optional[ConcurrencyGate] = None,
        site_gate: Optional[PerSiteConcurrencyGate] = None,
        breaker: Optional[CircuitBreaker] = None,
        synonyms: Optional[Dict[str, List[str]]] = None,
        quota: Optional[Any] = None,
        pacer: Optional[ProviderPacer] = None,
        reranker_scorer: Optional[Any] = None,
    ) -> None:
        self.settings = settings
        self.backends = backends or build_backends(
            local_index_max_documents=getattr(settings, "local_index_max_documents", 10000))
        self.cache = cache or ResponseCache(enabled=settings.cache_enabled)
        self.gate = gate or ConcurrencyGate(settings.search_max_concurrent, settings.search_acquire_timeout_seconds)
        self.site_gate = site_gate or PerSiteConcurrencyGate(
            settings.search_per_site_concurrent, settings.search_acquire_timeout_seconds,
            limits=settings.search_provider_concurrency)
        self.pacer = pacer or ProviderPacer(settings.search_provider_min_intervals)
        self._rerank_scorer = reranker_scorer
        self.synonyms = synonyms
        self.policy = RetryPolicy(settings.retry_max_attempts, settings.retry_base_delay_seconds,
                                  settings.retry_max_delay_seconds)
        self.breaker = breaker or PersistentCircuitBreaker(
            settings.breaker_failure_threshold,
            settings.breaker_cooldown_seconds,
            blocked_cooldown=settings.breaker_block_cooldown_seconds,
            state_path=state_dir() / "search-health.sqlite3",
        )
        # Provider mesh (M1) — built lazily; inert with zero keys configured.
        self._mesh = None
        self._quota = quota

    # ------------------------------------------------------------ public
    def search(self, question: str, *, filters: Optional[SearchFilters] = None,
               options: Optional[SearchOptions] = None, context: Any = None) -> SearchResponse:
        # Query hygiene: strip control/invisible characters (bidi overrides can
        # make a query display differently from what is sent), normalize
        # whitespace, and enforce the length limit.
        try:
            question = sanitize_query(question, self.settings.search_max_query_chars)
        except ValueError as exc:
            raise FilterError(str(exc)) from exc
        filters = filters or SearchFilters()
        options = options or SearchOptions(max_results=self.settings.search_max_results)
        configured_budget = float(self.settings.search_timeout_seconds)
        budget_seconds = min(configured_budget, options.timeout_seconds) if options.timeout_seconds is not None else configured_budget
        chain, readiness = self.resolve_chain_with_readiness(options.engines)

        specialist_names = (
            list(specialist_search_engines(question))
            if self.settings.search_specialist_engines and not options.engines else []
        )
        payload = {
            "q": question, "filters": filters.to_dict(), "max": options.max_results,
            "engines": chain, "specialists": specialist_names,
            "paid_provider": (self.settings.backup_search_provider.strip().lower()
                              if "paid-backup" in chain else ""),
            "reformulate": options.reformulate,
            "adaptive_queries": self.settings.search_adaptive_queries,
            "paid_fallback_on_low_coverage": self.settings.search_paid_fallback_on_low_coverage,
            "min": self.settings.search_min_engines, "offset": options.offset,
            "timeout_seconds": budget_seconds,
        }
        ttl = self.settings.cache_search_ttl_seconds
        if options.cache == "use":
            cached = self.cache.get(_CACHE_NS, payload, ttl)
            if cached is not None:
                value, age = cached
                response = SearchResponse.from_dict(value)
                response.cache = {"status": "hit", "age_seconds": round(age, 1), "fresh": True}
                response.budget = _budget_diagnostics(budget_seconds, time.monotonic(), [])
                return response

        started = time.monotonic()
        deadline = started + budget_seconds
        try:
            guard_until = getattr(self.gate, "guard_until", None)
            with (guard_until(deadline) if callable(guard_until) else self.gate):
                response = self._run(question, filters, options, chain, context,
                                     readiness=readiness, deadline=deadline)
        except Exception as exc:
            if failure_kind(exc) != KIND_BUDGET_EXHAUSTED:
                raise
            response = self._budget_response(question, filters, chain, readiness)
        response.budget = _budget_diagnostics(budget_seconds, started, response.outcomes)

        if options.cache != "bypass":
            cacheable = bool(response.results) and not response.degraded
            stored = self.cache.put(_CACHE_NS, payload, response.to_dict(), cacheable=cacheable)
            response.cache = {"status": "miss" if options.cache == "use" else "refresh",
                              "stored": stored, "fresh": True}
        else:
            response.cache = {"status": "bypass", "stored": False, "fresh": True}
        return response

    @staticmethod
    def _budget_response(question: str, filters: SearchFilters, chain: List[str],
                         readiness: Optional[Dict[str, Any]]) -> SearchResponse:
        outcomes = [EngineOutcome(name, "skipped", KIND_BUDGET_EXHAUSTED,
                                  detail="search budget exhausted before this provider", attempts=0,
                                  budget_scope=BUDGET_SEARCH) for name in chain]
        return SearchResponse(
            query=question, results=[], queries=[], outcomes=outcomes, fallbacks=[],
            filters={"requested": filters.to_dict(), "report": {}}, cache={}, dedup_log=[],
            no_results_reason=KIND_BUDGET_EXHAUSTED,
            summary="search budget exhausted before providers could run",
            engine_readiness=readiness or {}, provider_contributions=provider_contributions(outcomes, [], readiness),
        )

    def resolve_chain(self, requested: Sequence[str] = ()) -> List[str]:
        """The effective engine chain (kept for callers that want only it)."""
        return self.resolve_chain_with_readiness(requested)[0]

    def resolve_chain_with_readiness(self, requested: Sequence[str] = ()) -> tuple:
        """(chain, readiness) — configured engines that can actually serve.

        An engine whose optional prerequisite is missing is *not configured*,
        not *failing*. It is dropped from the effective chain and reported
        separately, so the default chain is not permanently degraded by an
        optional bridge nobody installed.
        """
        explicit = bool(requested)
        names = list(requested) or list(self.settings.search_engines)
        # The local metadata index is an opt-in-by-availability supplementary
        # lane, placed last so fresh public providers retain priority. Explicit
        # engine selections remain exact and never gain an implicit backend.
        if not explicit and "local-index" in self.backends and "local-index" not in names:
            names.append("local-index")
        if not explicit and self.settings.searxng_instances and "searxng" not in names:
            # A private metasearch instance joins the free-source chain only
            # when the operator explicitly configured one.
            insert_at = names.index("bing") if "bing" in names else len(names)
            names.insert(insert_at, "searxng")
        if (not explicit and self.settings.backup_search_provider.strip()
                and self.settings.backup_search_api_key.strip()
                and "paid-backup" not in names):
            names.append("paid-backup")
        expanded: List[str] = []
        for name in names:
            for real in LEGACY_ALIASES.get(name, (name,)):
                if real not in self.backends:
                    raise FilterError(f"unknown search engine {name!r}; known: {sorted(self.backends)}")
                if real not in expanded:
                    expanded.append(real)
        readiness: Dict[str, Any] = {}
        ready: List[str] = []
        for name in expanded:
            backend = self.backends[name]
            try:
                available, reason = backend.availability()
            except Exception:  # pragma: no cover - defensive
                available, reason = True, ""
            readiness[name] = {"available": bool(available),
                               "reason": reason,
                               "paginated": bool(getattr(backend, "paginated", False))}
            if available:
                try:
                    readiness[name]["health"] = self.breaker.state(name)
                except Exception:  # pragma: no cover - custom breaker
                    pass
            if available:
                ready.append(name)
            elif explicit:
                # An explicitly requested engine that cannot serve is still
                # reported, so the caller is not silently given less than
                # they asked for.
                readiness[name]["requested_explicitly"] = True
        return ready, readiness

    # --------------------------------------------------- provider mesh (M1)
    def _mesh_handles(self):
        """(registry, quota, router), built once per engine instance."""
        if self._mesh is None:
            from .providers.quota import QuotaTracker
            from .providers.registry import build_default_registry
            from .providers.router import Router
            registry = build_default_registry(self.backends)
            quota = self._quota or QuotaTracker()
            self._mesh = (registry, quota,
                          Router(registry, quota,
                                 enabled=self.settings.search_mesh_enabled, breaker=self.breaker))
        return self._mesh

    def _lane_configured(self, name: str) -> bool:
        if name == "brave":
            return bool(self.settings.brave_api_key.strip())
        if name == "tavily":
            return bool(self.settings.tavily_api_key.strip())
        if name == "google-pse":
            return bool(self.settings.google_pse_api_key.strip()
                        and self.settings.google_pse_cx.strip())
        return True

    def _route_mesh(self, chain: List[str], question: str, filters: SearchFilters,
                    readiness: Optional[Dict[str, Any]]):
        """Quota-aware routing: order the chain for this query-shape and add
        the lanes the shape calls for.

        The mesh engages only when it is actually in play — a free-tier key is
        configured or the shape calls for a mesh lane (site:). With zero keys
        and an ordinary query the chain is returned unchanged: Tier-A is
        byte-identical, and nothing is written to quota state.
        """
        if readiness is None:
            readiness = {}
        from .providers.base import QueryShape
        registry, _quota, router = self._mesh_handles()
        shape = QueryShape.from_query(
            question,
            include_domains=tuple(filters.include_domains),
            date_from=filters.date_from or "",
            date_to=filters.date_to or "",
            language=filters.language or "",
        )
        chain = list(chain)
        # Keep historical metadata retrieval behind every fresh or keyed
        # provider, regardless of mesh scoring and newly injected lanes.
        local_tail = [name for name in chain if name == "local-index"]
        if local_tail:
            chain = [name for name in chain if name != "local-index"]

        def _add(name: str) -> None:
            if name in chain or name not in self.backends:
                return
            if not self._lane_configured(name):
                return
            chain.append(name)
            readiness[name] = {"available": True, "reason": "", "paginated": False,
                               "mesh_routed": True}

        if shape.hard:
            _add("google-pse")        # reserved lane: hard shapes only
        if shape.site:
            _add("common-crawl")      # C-2: structural site: lane (open data)
        _add("brave")                 # free-tier accelerators join when keyed
        _add("tavily")
        keyed = any(self._lane_configured(name) and name in chain
                    for name in ("brave", "tavily", "google-pse"))
        mesh_active = keyed or shape.site or any(
            name in chain for name in ("brave", "tavily", "google-pse",
                                       "brave-web", "google-web", "marginalia",
                                       "mwmbl", "stract", "common-crawl"))
        if not mesh_active:
            return chain + local_tail, shape, False
        return router.order(chain, shape) + local_tail, shape, True

    def _mesh_account(self, outcomes: List[Any], shape: Any) -> Dict[str, Any]:
        """Spend quota for attempted lanes and record shape success.

        A provider call counts against its free tier even when the provider
        answers with an error — that is what the quota means. Shape history
        feeds the router's ordering for the next query of the same shape.
        """
        registry, quota, _router = self._mesh_handles()
        seen: Dict[str, int] = {}
        for outcome in outcomes:
            spec = registry.spec(outcome.engine)
            if spec is None or outcome.attempts <= 0:
                continue
            seen[outcome.engine] = seen.get(outcome.engine, 0) + outcome.attempts
            if outcome.status in ("results", "failed"):
                quota.record_outcome(outcome.engine, shape, outcome.status == "results")
        for name, attempts in seen.items():
            quota.spend(name, registry.spec(name), n=attempts)
        return quota.snapshot(registry.specs())

    # ----------------------------------------------------------- pipeline
    def _run(self, question: str, filters: SearchFilters, options: SearchOptions,
             chain: List[str], context: Any,
             readiness: Optional[Dict[str, Any]] = None, deadline: Optional[float] = None) -> SearchResponse:
        original_question = question
        query_plan = compile_query(question, filters)
        question = query_plan.ranking_query
        filters = query_plan.filters
        scope_scopes = query_plan.site_scopes

        # A news question that names an explicit time window ("today", "last
        # 24 hours", "last seven days") gets a real recency constraint. It is
        # applied only when the caller has not set their own date filter, and
        # undated results are still kept (exclude_unknown_dates stays off) so
        # the window sharpifies ranking/discovery without silently hiding
        # results whose date is unknown. The news backends use it natively.
        news_intent = detect_news_intent(question)
        if (news_intent.is_news and news_intent.explicit_window
                and self.settings.news_engines_enabled
                and not filters.date_from and not filters.date_to):
            filters = replace(filters, date_from=news_intent.date_from,
                              date_to=news_intent.date_to)

        # Provider mesh (M1): quota-aware ordering for this query-shape, plus
        # the lanes the shape calls for (site: -> Common Crawl; hard shapes ->
        # reserved Google PSE). With zero keys configured and no mesh lane in
        # play the chain is untouched — Tier-A behavior is preserved exactly.
        mesh_shape = None
        mesh_active = False
        if self.settings.search_mesh_enabled:
            chain, mesh_shape, mesh_active = self._route_mesh(
                chain, query_plan.provider_query, filters, readiness)

        # Intent-matched public APIs complement the general engines on their
        # own domains (scholarship, code repositories, and software questions).
        # They are never added when the caller explicitly chooses engines.
        chain = list(chain)
        readiness = dict(readiness or {})
        if self.settings.search_specialist_engines and not options.engines:
            routed = specialist_search_engines(query_plan.provider_query)
            for name in reversed(routed):
                backend = self.backends.get(name)
                if backend is None:
                    continue
                # Each news lane can be turned off independently; a disabled
                # lane is simply not routed, never reported as a failure.
                if name == "sitemaps" and not self.settings.news_archive_enabled:
                    continue
                if name == "publisher-feeds" and not self.settings.news_publisher_feeds_enabled:
                    continue
                if name in ("bing-news", "google-news") and not self.settings.news_engines_enabled:
                    continue
                try:
                    available, reason = backend.availability()
                except Exception:  # pragma: no cover - defensive
                    available, reason = True, ""
                readiness[name] = {
                    "available": bool(available), "reason": reason,
                    "paginated": bool(getattr(backend, "paginated", False)),
                    "intent_routed": True,
                }
                if available and name not in chain:
                    chain.insert(0, name)

        if options.reformulate:
            queries = _reformulate(query_plan.provider_query, self.settings.reformulate_max_queries,
                                   self.synonyms if self.synonyms is not None else _default_synonyms())
        else:
            queries = [{"text": query_plan.provider_query, "strategy": "original"}]
        if query_plan.excluded_terms or query_plan.exact_phrases:
            preserved_queries = []
            for item in queries:
                text = item["text"]
                if query_plan.excluded_terms:
                    text = query_plan.preserve_exclusions(text)
                text = query_plan.preserve_phrases(text)
                preserved_queries.append({**item, "text": text})
            queries = preserved_queries

        # A configured paid backup is deferred until all keyless query forms
        # have had a chance to answer. That prevents a multi-form search from
        # spending the key once per variant. Unless the operator opts into
        # quality-based fallback, it is called only when the free engine set
        # cannot meet its configured redundancy target.
        paid_configured = "paid-backup" in chain
        defer_paid = paid_configured and not options.engines
        search_chain = [name for name in chain if not (defer_paid and name == "paid-backup")]

        if deadline is None:
            deadline = time.monotonic() + float(self.settings.search_timeout_seconds)
        all_hits: List[SearchHit] = []
        outcomes: List[Any] = []
        fallbacks: List[Dict[str, str]] = []
        used_queries: List[Dict[str, str]] = []
        unique_urls = set()

        def _quality_sufficient(hits: List[SearchHit], _succeeded: List[str]) -> bool:
            """Whether this query form has enough useful candidates to stop.

            Provider success is transport health, not search quality. Keep
            looking when the candidate pool is too small or only partially
            covers the original subject. Hard filters are applied before this
            check, so out-of-scope candidates cannot satisfy the stop rule.
            """
            candidates = _filtered_preview(hits)
            if not candidates:
                return False
            unique = {
                canonical_url(hit.url) or hit.url
                for hit in candidates
                if hit.url
            }
            # Two distinct usable URLs are the conservative bootstrap depth:
            # enough to avoid a one-hit false stop while preserving the
            # existing bounded provider-chain latency. Tune this on the
            # failure ledger rather than assuming every query needs five.
            needed = min(2, max(1, options.max_results))
            if len(unique) < needed:
                return False
            coverage = assess_coverage(question, candidates)
            # UNKNOWN means the query has no distinctive terms with which to
            # judge relevance. Do not treat absence of evidence as sufficient;
            # let the next provider try before stopping this query form.
            return coverage.get("status") == "good"

        def _one(q: Dict[str, str]):
            return run_chain(
                q["text"], filters, options.max_results, search_chain, self.backends, context,
                min_engines=self.settings.search_min_engines, policy=self.policy,
                breaker=self.breaker, site_gate=self.site_gate,
                offset=options.offset, pacer=self.pacer,
                provider_retries=self.settings.search_provider_retries, deadline=deadline,
                stop_when=_quality_sufficient,
            )

        def _append(q: Dict[str, str], chain_result: Any) -> None:
            used_queries.append(q)
            all_hits.extend(chain_result.hits)
            outcomes.extend(chain_result.outcomes)
            fallbacks.extend(chain_result.fallbacks)
            for hit in chain_result.hits:
                key = canonical_url(hit.url)
                if key:
                    unique_urls.add(key)

        def _filtered_preview(hits: List[SearchHit]) -> List[SearchHit]:
            public, _rejected = self._public_only([replace(hit) for hit in hits])
            kept, _report = self._post_filter(public, filters, scope_scopes)
            kept = [hit for hit in kept if not violates_exclusions(hit, query_plan)]
            if options.exclude_urls:
                excluded = {canonical_url(str(url)) or str(url) for url in options.exclude_urls}
                kept = [hit for hit in kept
                        if (canonical_url(hit.url) or hit.url) not in excluded]
            return kept

        def _needs_more_queries() -> bool:
            current = _filtered_preview(all_hits)
            if not current:
                return True
            coverage_now = assess_coverage(question, current)
            if coverage_now.get("status") in ("low", "partial"):
                return True
            current_urls = {canonical_url(hit.url) or hit.url for hit in current}
            return len(current_urls) < options.max_results

        if self.settings.search_adaptive_queries and options.reformulate and len(queries) > 1:
            # Search the full query first. Only spend requests on focus,
            # jurisdiction, or decomposed forms when that first result set is
            # weak or too short. Query order and stopping are deterministic.
            for query_form in queries:
                if used_queries and not _needs_more_queries():
                    break
                _append(query_form, _one(query_form))
        elif self.settings.search_parallel_queries and len(queries) > 1:
            # Compatibility mode for deployments that explicitly turn
            # adaptive planning off: retain the previous eager-parallel plan.
            workers = min(len(queries), max(1, self.settings.search_max_concurrent))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                chain_results = list(pool.map(_one, queries))
            for query_form, chain_result in zip(queries, chain_results, strict=False):
                _append(query_form, chain_result)
        else:
            for query_form in queries:
                _append(query_form, _one(query_form))
                if len(unique_urls) >= options.max_results:
                    break

        # Compute the free-only verdict before an optional, explicitly enabled
        # quality fallback. Cloned hits keep the later security normalization
        # and URL unwrapping from mutating the evidence used for this decision.
        preview_filtered = _filtered_preview(all_hits)
        free_coverage = assess_coverage(question, preview_filtered)
        paid_outcomes = [o for o in outcomes if o.engine == "paid-backup"]
        paid_attempted = any(o.attempts > 0 for o in paid_outcomes)
        paid_fallback: Dict[str, Any] = {
            "configured": paid_configured,
            "attempted": paid_attempted,
            "trigger": ("explicit_engine" if paid_attempted and options.engines else
                        "keyless_chain_exhausted" if paid_attempted else
                        "not_configured" if not paid_configured else "not_needed"),
            "free_coverage": free_coverage,
        }
        free_result_engines = {
            o.engine for o in outcomes
            if o.engine != "paid-backup" and o.status == "results"
        }
        redundancy_shortfall = len(free_result_engines) < max(1, self.settings.search_min_engines)
        needs_quality_fallback = (
            self.settings.search_paid_fallback_on_low_coverage
            and free_coverage.get("status") == "low"
        )
        if (defer_paid and not paid_attempted
                and (redundancy_shortfall or needs_quality_fallback)):
            trigger = "low_coverage" if needs_quality_fallback else "keyless_chain_exhausted"
            paid_form = {"text": query_plan.provider_query, "strategy": "paid_fallback_" + trigger}
            paid_result = run_chain(
                query_plan.provider_query, filters, options.max_results, ["paid-backup"], self.backends,
                context, min_engines=1, policy=self.policy, breaker=self.breaker,
                site_gate=self.site_gate, offset=options.offset, pacer=self.pacer,
                provider_retries=self.settings.search_provider_retries, deadline=deadline,
            )
            _append(paid_form, paid_result)
            paid_fallback["attempted"] = any(o.attempts > 0 for o in paid_result.outcomes)
            paid_fallback["trigger"] = trigger
        elif (defer_paid and not paid_attempted and paid_configured
              and free_coverage.get("status") == "low"):
            paid_fallback["trigger"] = "low_coverage_not_enabled"

        public_hits, rejected = self._public_only(all_hits)
        # Best-effort ingestion of public SERP metadata. Never persist queries
        # or page bodies, and never make the normal result path depend on the
        # optional local index (including missing FTS5, disk-full, or lock
        # errors). The index itself rejects local-index hits and non-public
        # URLs; ingestion is deliberately after URL security normalization.
        local_backend = self.backends.get("local-index")
        if local_backend is not None:
            try:
                available, _reason = local_backend.availability()
                index = getattr(local_backend, "index", None)
                add_hits = getattr(index, "add_hits", None)
                if available and callable(add_hits):
                    add_hits(public_hits)
            except Exception:
                pass
        filtered, filter_report = self._post_filter(public_hits, filters, scope_scopes)
        before_exclusions = len(filtered)
        filtered = [hit for hit in filtered if not violates_exclusions(hit, query_plan)]
        excluded_by_term = before_exclusions - len(filtered)
        if excluded_by_term:
            filter_report["query_excluded_terms_dropped"] = excluded_by_term
            filter_report.setdefault("applied_post", []).append("query_excluded_terms")

        # Cross-query de-duplication: the caller supplies the URLs it has
        # already collected, and they are dropped here. Dedup inside one
        # response cannot stop a sweep from returning (and re-paying for)
        # the same pages over and over.
        if options.exclude_urls:
            seen = {str(u) for u in options.exclude_urls}
            canonical_seen = {canonical_url(u) or str(u) for u in options.exclude_urls}
            before = len(filtered)
            filtered = [h for h in filtered
                        if h.url not in seen and (canonical_url(h.url) or h.url) not in canonical_seen]
            dropped = before - len(filtered)
            if dropped:
                filter_report["excluded_seen"] = dropped
                filter_report.setdefault("applied_post", []).append("exclude_urls")
        filter_report["non_public_dropped"] = rejected
        for hit in filtered:
            # Scan the raw text first: sanitizing strips invisible characters,
            # which is itself a signal worth reporting.
            hit.security_flags = content_guard.scan(f"{hit.title} {hit.snippet}")
            if is_test_host(hit.url) and "test_host" not in hit.security_flags:
                hit.security_flags = sorted({*hit.security_flags, "test_host"})
            if not hit.published_at:
                found, source = extract_date(hit.snippet, hit.url)
                if found:
                    hit.published_at = found
                    hit.raw["date_evidence"] = source
                    # A date recovered from the page content is a date *about
                    # the content*; it is a publication-ish date, not the
                    # source's revision timestamp.
                    hit.date_kind = "publication"
            hit.title = content_guard.sanitize(hit.title, 200)
            hit.snippet = content_guard.sanitize(hit.snippet, 400)

        groups, dedup_log = dedup(filtered, self.settings.dedup_title_similarity,
                                  syndication=news_intent.is_news and self.settings.news_engines_enabled)
        rerank_diag: Dict[str, Any] = {}
        results = self._rank(question, groups, options.max_results, rerank_diag)
        # Belt and braces (T5): filtering already dropped off-scope hits, but
        # no path may return a result that violates a `site:` scope while the
        # response claims the scope was applied. Enforce it again on ranked
        # output and attribute any drop to the scope.
        if scope_scopes:
            scoped = [r for r in results
                      if any(scope_matches(r.url, s) for s in scope_scopes)]
            if len(scoped) != len(results):
                dropped_scope = len(results) - len(scoped)
                filter_report["dropped_site_scope"] = (
                    filter_report.get("dropped_site_scope", 0) + dropped_scope)
                filter_report["dropped"] = filter_report.get("dropped", 0) + dropped_scope
                results = scoped
        if rerank_diag.get("enabled"):
            filter_report["rerank"] = rerank_diag

        # Recent-news verification: read the top publisher pages to corroborate
        # the feed's publication date against the page's own metadata and to
        # confirm the article actually addresses the topic. Bounded and honest:
        # a page that cannot be read keeps its feed date but is marked
        # unverified, never silently presented as confirmed fresh evidence.
        if (news_intent.is_news and self.settings.news_engines_enabled
                and self.settings.news_verify_dates and results and context is not None):
            self._verify_news(question, results, news_intent, context)

        flags = sorted({f for r in results for f in r.security_flags})
        engine_answered = any(o.status in ("results", "empty") for o in outcomes)
        any_failed = any(o.status in ("failed", "skipped") for o in outcomes)
        global_budget_exhausted = any(o.kind == KIND_BUDGET_EXHAUSTED
                                      and getattr(o, "budget_scope", "") in ("", BUDGET_SEARCH) for o in outcomes)
        coverage = assess_coverage(question, results)
        # Site-scope outcome (T5): a present scope that no returned result
        # satisfies is an explicit failure, distinct from "no results exist".
        site_satisfied = 0
        site_outcome = "not_applicable"
        if scope_scopes:
            site_satisfied = sum(
                1 for r in results if any(scope_matches(r.url, s) for s in scope_scopes))
            site_outcome = "satisfied" if site_satisfied else "unsatisfied"
        if results:
            # Results are not the same as an answer. When nothing in the
            # result set addresses the question, the response must not
            # claim a clean "none".
            reason = "none" if coverage.get("status") != "low" else "low_coverage"
        elif all_hits:
            # Hits existed but none survived the public-URL guard or the
            # filters: say so instead of claiming the web has no results.
            reason = "filtered_out"
        elif global_budget_exhausted:
            reason = KIND_BUDGET_EXHAUSTED
        elif not engine_answered and any_failed:
            reason = "engines_failed"
        else:
            reason = "no_results"
        if scope_scopes and not results and reason != KIND_BUDGET_EXHAUSTED:
            # The caller must be able to distinguish "the web has nothing in
            # this scope" from a plain empty web: the operator was honoured
            # (everything off-scope was dropped) and nothing satisfied it.
            reason = "site_scope_unsatisfied"
        shortfall = ""
        if 0 < len(results) < options.max_results:
            merges = sum(1 for e in dedup_log if e.get("action") == "merge")
            intent = classify_query(question)
            wiki_cap_applies = intent.answer_type in (
                "procedure", "statistic", "current_event", "comparison", "error")
            wiki_groups = sum(1 for g in groups if domain_of(g.hits[0].url).endswith("wikipedia.org"))
            if wiki_cap_applies and wiki_groups > 1:
                shortfall = "capped"
            elif merges >= (options.max_results - len(results)) and merges:
                shortfall = "deduped"
            elif filter_report.get("dropped", 0):
                shortfall = "filtered"
            else:
                shortfall = "exhausted"
        if scope_scopes and not results:
            shortfall = "site_scope_unsatisfied"
        summary = _summarize(question, results, outcomes, reason, filter_report)
        if shortfall:
            summary += f"; shortfall: {shortfall} ({len(results)}/{options.max_results})"
        if scope_scopes:
            summary += f"; site: scope {site_outcome} ({', '.join(scope_scopes)})"
        if rerank_diag.get("enabled") and not rerank_diag.get("applied"):
            summary += (f"; reranker unavailable ({rerank_diag.get('reason', '')}); "
                        "ranking unchanged")

        # Answer coverage: retrieval completed is not the same as the question
        # being addressed. The verdict travels with the results.
        if coverage.get("status") == "low" and results:
            summary += f"; coverage: {coverage.get('note')}"
        if paid_fallback.get("attempted"):
            summary += f"; paid fallback attempted ({paid_fallback.get('trigger')})"
        elif paid_fallback.get("trigger") == "low_coverage_not_enabled":
            summary += "; low coverage; paid quality fallback is not enabled"
        not_configured = sorted(
            name for name, info in (readiness or {}).items()
            if not info.get("available"))
        if not_configured:
            summary += (f"; not configured (skipped, not failed): {', '.join(not_configured)}")

        # Recent-news diagnostics: make the recency story auditable. A caller
        # can see the detected window, how many results carry a publication
        # date, and how many were actually read and corroborated — instead of
        # trusting an undated list or an unverified "fresh" claim.
        news_diag: Dict[str, Any] = {}
        if news_intent.is_news:
            dated = [r for r in results if r.published_at]
            verified = [r for r in results if r.news_verification.get("read")]
            corroborated = [r for r in verified if r.news_verification.get("date_corroborated")]
            topic_ok = [r for r in verified if r.news_verification.get("topic_match")]
            news_diag = {
                "is_news": True,
                "is_archive": news_intent.is_archive,
                "window_days": news_intent.window_days,
                "effective_window_days": news_intent.effective_window_days(),
                "explicit_window": news_intent.explicit_window,
                "window_evidence": news_intent.window_evidence,
                "date_from": news_intent.date_from,
                "date_to": news_intent.date_to,
                "results": len(results),
                "with_publication_date": len(dated),
                "pages_read": len(verified),
                "dates_corroborated": len(corroborated),
                "topic_matched": len(topic_ok),
                "high_confidence_dates": sum(1 for r in results if r.date_confidence == "high"),
                "verification_enabled": bool(self.settings.news_verify_dates),
            }
            if results and not dated:
                summary += "; news: no result carries a verifiable publication date"
            elif dated and not verified and self.settings.news_verify_dates:
                summary += "; news: publication dates are from feeds, not yet page-verified"

        # Story-level view: eight copies of one wire report are one story, and
        # a developing event has a first report and a latest update. Only real
        # publication dates order the timeline; undated stories are counted but
        # never placed on it.
        events_diag: Dict[str, Any] = {}
        trend_signals: List[Dict[str, Any]] = []
        if news_intent.is_news and self.settings.news_events_enabled and results:
            from .events import build_timeline, detect_trends
            timeline = build_timeline(original_question, results)
            events_diag = timeline.to_dict()
            trend_signals = [signal.to_dict() for signal in detect_trends(
                original_question, results, window_days=max(1, self.settings.news_trend_window_days))]
            if timeline.story_count and timeline.story_count < len(results):
                noun = "story" if timeline.story_count == 1 else "stories"
                summary += (f"; {len(results)} results grouped into "
                            f"{timeline.story_count} {noun}")
            if timeline.note:
                summary += f"; timeline: {timeline.note}"

        provider_diagnostics: Dict[str, Any] = {}
        if mesh_active and mesh_shape is not None:
            provider_diagnostics = self._mesh_account(outcomes, mesh_shape)

        verification_counts: Dict[str, Dict[str, int]] = {}
        per_result_verification: List[Dict[str, Any]] = []
        for rank, result in enumerate(results, start=1):
            report = query_plan.verify_result(result)
            per_result_verification.append({
                "rank": rank, "url": result.url, **report,
            })
            for constraint, evidence in report["constraints"].items():
                bucket = verification_counts.setdefault(
                    constraint, {"PASS": 0, "FAIL": 0, "UNKNOWN": 0})
                bucket[evidence["status"]] = bucket.get(evidence["status"], 0) + 1
        query_plan_report = query_plan.to_dict()
        query_plan_report["verification"] = {
            "result_count": len(results),
            "constraints": verification_counts,
            "results": per_result_verification,
            "site_scope": {
                "scopes": list(scope_scopes),
                "wildcard_scopes": list(query_plan.wildcard_site_scopes),
                "outcome": site_outcome,
                "satisfied_results": site_satisfied,
                "returned_results": len(results),
            },
        }

        return SearchResponse(
            query=original_question,
            results=results,
            shortfall_reason=shortfall,
            queries=used_queries,
            outcomes=outcomes,
            fallbacks=fallbacks,
            filters={"requested": filters.to_dict(), "report": filter_report,
                     "query_plan": query_plan_report},
            cache={},
            dedup_log=dedup_log,
            no_results_reason=reason,
            security_flags=flags,
            summary=summary,
            engine_readiness=readiness or {},
            coverage=coverage,
            paid_fallback=paid_fallback,
            news=news_diag,
            events=events_diag,
            trends=trend_signals,
            providers=provider_diagnostics,
            provider_contributions=provider_contributions(outcomes, results, readiness),
        )

    # --------------------------------------------------------- filtering
    @staticmethod
    def _public_only(hits: List[SearchHit]):
        """Drop hits whose URL is not a public http(s) target (localhost, private
        IPs, credentials, odd schemes). A SERP can be hostile; these must never
        reach the agent's next step as 'results'."""
        kept: List[SearchHit] = []
        rejected = 0
        for hit in hits:
            try:
                hit.url = normalize_public_http_url(unwrap_wrapper(hit.url))
            except ValueError:
                rejected += 1
                continue
            kept.append(hit)
        return kept, rejected

    @staticmethod
    def _post_filter(hits: List[SearchHit], f: SearchFilters,
                     scope_domains: Sequence[str] = ()):
        report: Dict[str, Any] = {"applied_post": [], "date_unknown_kept": 0, "dropped": 0,
                                  "dropped_site_scope": 0, "dropped_include_domains": 0,
                                  "dropped_exclude_domains": 0, "dropped_file_type": 0,
                                  "dropped_date": 0}
        if f.include_domains:
            report["applied_post"].append("include_domains")
        if scope_domains:
            report["applied_post"].append("site_operator")
        if f.exclude_domains:
            report["applied_post"].append("exclude_domains")
        if f.file_type:
            report["applied_post"].append("file_type")
        if f.date_from or f.date_to:
            report["applied_post"].append("date")
        kept: List[SearchHit] = []
        for hit in hits:
            host = domain_of(hit.url)
            if f.include_domains and not any(domain_matches(host, d) for d in f.include_domains):
                report["dropped"] += 1
                continue
            # The `site:` operator is an explicit scope: a result outside it
            # is not a result for this query, however well it ranked.
            if scope_domains and not any(scope_matches(hit.url, d)
                                         for d in scope_domains):
                report["dropped"] += 1
                continue
            if f.exclude_domains and any(domain_matches(host, d) for d in f.exclude_domains):
                report["dropped"] += 1
                continue
            if f.file_type and not hit.url.lower().split("?")[0].endswith("." + f.file_type):
                report["dropped"] += 1
                continue
            if f.date_from or f.date_to:
                if not hit.published_at:
                    # A recency window cannot be enforced by keeping results
                    # whose date is unknown — unless the caller says to keep
                    # them (the default, so the filter never hides results
                    # silently).
                    if f.exclude_unknown_dates:
                        report["dropped"] += 1
                        report["dropped_date"] += 1
                        report["date_unknown_dropped"] = report.get("date_unknown_dropped", 0) + 1
                        continue
                    report["date_unknown_kept"] += 1
                else:
                    day = hit.published_at[:10]
                    try:
                        date.fromisoformat(day)
                    except ValueError:
                        if f.exclude_unknown_dates:
                            report["dropped"] += 1
                            report["dropped_date"] += 1
                            report["date_unknown_dropped"] = report.get("date_unknown_dropped", 0) + 1
                            continue
                        report["date_unknown_kept"] += 1
                        report["date_invalid_kept"] = report.get("date_invalid_kept", 0) + 1
                    else:
                        if ((f.date_from and day < f.date_from)
                                or (f.date_to and day > f.date_to)):
                            report["dropped"] += 1
                            report["dropped_date"] += 1
                            continue
            kept.append(hit)
        return kept, report

    # ----------------------------------------------------------- ranking
    def _rank(self, question: str, groups, max_results: int,
              rerank_diag: Optional[Dict[str, Any]] = None) -> List[RankedResult]:
        s = self.settings
        intent = classify_query(question)
        news_intent = detect_news_intent(question)
        is_news = news_intent.is_news and s.news_engines_enabled
        if is_news:
            # News weight profile: recency is part of relevance for a news
            # question, and publisher credibility matters more than a generic
            # domain suffix. The relevance gate below still runs on pure
            # relevance, so this never lets an off-topic page win on recency.
            weights = {"relevance": s.news_weight_relevance,
                       "authority": s.news_weight_authority,
                       "freshness": s.news_weight_freshness,
                       "agreement": s.news_weight_agreement,
                       "source_quality": s.news_source_quality_weight}
        else:
            weights = {"relevance": s.weight_relevance, "authority": s.weight_authority,
                       "freshness": s.weight_freshness, "agreement": s.weight_agreement}
        # News decays on a much shorter half-life than evergreen content; a
        # 365-day half-life made a year-old article look as fresh as today's.
        half_life = s.news_freshness_half_life_days if is_news else s.freshness_half_life_days
        # An archive question is the exception: for "climate policy in 2019" a
        # 2019 article is exactly right, and decaying it toward zero would rank
        # the correct answer last. The date window does the selecting, so
        # freshness is held neutral instead of rewarding newness.
        flat_freshness = is_news and news_intent.is_archive
        engines_with_results = {h.engine for g in groups for h in g.hits}
        n_engines = max(1, len(engines_with_results))
        today = today_utc()
        ranked: List[RankedResult] = []
        for group in groups:
            hits = group.hits
            engines = sorted({h.engine for h in hits})
            ranks: Dict[str, int] = {}
            for h in hits:
                ranks[h.engine] = min(h.position, ranks.get(h.engine, h.position))
            best_rank = min(ranks.values())
            title = max((h.title for h in hits), key=len)
            snippet = _best_snippet(hits, question)
            dates = sorted(h.published_at for h in hits if h.published_at)
            published = dates[0] if dates else None
            # A revision time is reported separately: it must never be
            # promoted to a publication date, but it is still useful
            # provenance ("this article was last edited then").
            modified = next((h.modified_at for h in hits if h.modified_at), None)
            # A real publication date always wins over a revision stamp.
            date_kind = ("publication" if any(h.date_kind == "publication" for h in hits)
                         else next((h.date_kind for h in hits if h.date_kind), ""))
            flags = sorted({f for h in hits for f in h.security_flags})
            rel = relevance(best_rank, title, snippet, question, url=group.hits[0].url,
                            answer_type=intent.answer_type)
            rel = round(min(1.0, rel * intent_multiplier(group.hits[0].url, intent)), 4)
            # Low-quality handling: injection-flagged groups are demoted, not
            # dropped. The flag itself still travels with the result.
            if any(f.startswith("prompt_injection:") for f in flags):
                rel = round(rel * _FLAGGED_RELEVANCE_FACTOR, 4)
            if "test_host" in flags:
                rel = round(rel * _FLAGGED_RELEVANCE_FACTOR, 4)
            factors = {
                "relevance": rel,
                "authority": authority(group.hits[0].url, s.authority_weights, s.default_authority),
                "freshness": (s.neutral_freshness if flat_freshness
                              else freshness(published, today, half_life, s.neutral_freshness)),
                "agreement": round(len(engines) / n_engines, 4),
            }
            # News only: publisher credibility is its own bounded factor, not
            # folded into relevance. Keeping relevance pure means the gate
            # below still reflects true topic match, and an established or
            # primary publisher can settle a near-tie without ever outranking
            # a clearly more relevant article. Non-news ranking is unchanged.
            if is_news:
                factors["source_quality"] = round(source_quality(group.hits[0].url), 4)
            # Relevance gate: recency must not rescue a result the query does
            # not match. A page published today scores ~1.0 on freshness, so
            # without this a dated piece of junk ("15 best pizza places",
            # refreshed weekly) outranks an undated page that actually answers
            # the question. Freshness is capped at neutral -- it can no longer
            # help, but it no longer lies about the page being timely either.
            gated = relevance_gate(
                factors, floor=getattr(s, "relevance_gate_floor", 0.30),
                neutral=s.neutral_freshness)
            queries = sorted({h.query for h in hits if h.query})
            ranked.append(RankedResult(
                title=title,
                url=group.hits[0].url,
                canonical_url=canonical_url(group.hits[0].url) or group.hits[0].url,
                snippet=snippet,
                score=combine(factors, weights),
                score_breakdown=factors,
                engines=engines,
                engine_ranks=ranks,
                published_at=published,
                date_status="known" if published else "unknown",
                queries=queries,
                security_flags=flags,
                merged_from=list(group.merged_urls),
                date_evidence=next((str(h.raw.get("date_evidence")) for h in hits
                                    if h.raw.get("date_evidence")), ""),
                modified_at=modified,
                date_kind=date_kind,
                freshness_gated=gated,
                date_confidence=_date_confidence(hits) if is_news else "",
            ))
        ranked.sort(key=lambda r: (-r.score, r.url))
        # Optional cross-encoder rerank (T8): blends into the combined score
        # for the top candidates; combine()/relevance_gate() above still ran
        # and their factors are preserved in score_breakdown.
        if getattr(s, "search_rerank_enabled", False) and ranked:
            self._apply_rerank(question, ranked, rerank_diag)
        # D5: Wikipedia is an entity/definition source. For procedure,
        # statistic, current-event, comparison and error questions it must not
        # fill the top slots with hub articles. Definitional/entity queries
        # keep full Wikipedia access.
        if intent.answer_type in ("procedure", "statistic", "current_event", "comparison", "error"):
            wiki_cap = 1
        elif intent.answer_type in ("definition", "entity_lookup"):
            wiki_cap = max_results
        else:
            wiki_cap = 2
        capped: List[RankedResult] = []
        wiki_seen = 0
        for r in ranked:
            if domain_of(r.url).endswith("wikipedia.org"):
                wiki_seen += 1
                if wiki_seen > wiki_cap:
                    continue
            capped.append(r)
        # No backfill beyond the cap: a short, honest list (reported via the
        # D6 shortfall reason) beats filling a procedure slot with hubs.
        return capped[:max_results]

    def _apply_rerank(self, question: str, ranked: List[RankedResult],
                      diag: Optional[Dict[str, Any]]) -> None:
        """Blend cross-encoder scores into the top candidates' scores.

        Failure is never fatal: any scorer problem leaves `ranked` exactly
        as the combined ranker produced it and records the reason in `diag`
        (which the caller surfaces in the degradation block).
        """
        s = self.settings
        top_n = max(1, int(getattr(s, "search_rerank_top_n", 50) or 50))
        weight = float(getattr(s, "search_rerank_weight", 0.25) or 0.0)
        weight = min(1.0, max(0.0, weight))
        from .reranker import DEFAULT_MODEL, score_hits

        model = str(getattr(s, "search_rerank_model", "") or DEFAULT_MODEL)
        info: Dict[str, Any] = {"enabled": True, "applied": False,
                                "model": model, "top_n": top_n, "weight": weight}
        head = ranked[:top_n]
        try:
            scores = score_hits(question, head, top_n=top_n, model=model,
                                scorer=getattr(self, "_rerank_scorer", None))
        except Exception as exc:
            info["reason"] = f"{type(exc).__name__}: {exc}"[:300]
            if diag is not None:
                diag.update(info)
            return
        for result, raw_score in zip(head, scores):
            try:
                value = float(raw_score)
            except (TypeError, ValueError):
                value = 0.0
            if value != value or value in (float("inf"), float("-inf")):
                value = 0.0
            value = min(1.0, max(0.0, value))
            result.score_breakdown["rerank"] = round(value, 4)
            result.score = round(result.score + weight * value, 6)
        ranked.sort(key=lambda r: (-r.score, r.url))
        info["applied"] = True
        info["reranked"] = len(head)
        if diag is not None:
            diag.update(info)

    # ------------------------------------------------------- news verification
    def _verify_news(self, question: str, results: List[RankedResult],
                     news_intent, context: Any) -> None:
        """Read the top publisher pages to corroborate dates and topic.

        For each of the top ``news_verify_top_n`` results this reads the actual
        publisher page through the normal retrieval infrastructure (static
        first, browser fallback for JS shells), extracts the page's own
        publication metadata, and checks that the article addresses the topic.
        The page's structured date is more authoritative than a feed pubDate,
        so it corroborates or corrects the feed date. A page that cannot be
        read keeps its feed date but is marked unverified — never silently
        presented as confirmed fresh evidence. Bounded and failure-tolerant:
        one unreadable page never aborts the others or the search.
        """
        from typing import cast

        from ..sources import get_source
        from ..sources.web import WebSource
        from .ranking import combine, freshness as _freshness, relevance_gate

        s = self.settings
        web = cast(WebSource, get_source("web"))
        if web is None:
            return
        q_terms = term_set(question)
        # Recompute with the same news weight profile used in _rank, so a
        # corrected date moves the score consistently with the original ranking.
        weights = {"relevance": s.news_weight_relevance,
                   "authority": s.news_weight_authority,
                   "freshness": s.news_weight_freshness,
                   "agreement": s.news_weight_agreement,
                   "source_quality": s.news_source_quality_weight}
        today = today_utc()
        half_life = s.news_freshness_half_life_days
        top_n = max(0, s.news_verify_top_n)
        for result in results[:top_n]:
            verification: Dict[str, Any] = {"read": False, "topic_match": False}
            try:
                artifact = web.read_url(result.url, context, mode="auto", max_chars=6000)
            except Exception as exc:  # a failed read is reported, not hidden
                verification["reason"] = type(exc).__name__
                verification["detail"] = str(getattr(exc, "detail", "") or exc)[:160]
                result.news_verification = verification
                continue
            verification["read"] = True
            verification["method"] = artifact.retrieval_method
            content = artifact.content or ""
            # Topic check: a meaningful share of the question's content terms
            # must appear in the article body, or it is not evidence for it.
            body_terms = term_set(content)
            overlap = (len(q_terms & body_terms) / len(q_terms)) if q_terms else 0.0
            verification["topic_overlap"] = round(overlap, 3)
            verification["topic_match"] = overlap >= 0.4
            dates = (artifact.metadata or {}).get("article_dates") or {}
            page_pub = dates.get("published_at")
            page_mod = dates.get("modified_at")
            if page_mod and not result.modified_at:
                result.modified_at = page_mod
            if page_pub:
                feed_date = result.published_at
                verification["page_published_at"] = page_pub
                verification["feed_published_at"] = feed_date
                verification["date_corroborated"] = bool(feed_date and feed_date == page_pub)
                # The page's structured metadata wins over the feed pubDate.
                if feed_date != page_pub:
                    result.published_at = page_pub
                    result.date_evidence = str(dates.get("published_evidence") or "page:metadata")
                    result.date_kind = "publication"
                    result.date_status = "known"
                    # Recompute freshness/score so ranking reflects the verified date.
                    result.score_breakdown["freshness"] = _freshness(
                        page_pub, today, half_life, s.neutral_freshness)
                    result.score = combine(result.score_breakdown, weights)
                result.date_confidence = "high"
            else:
                verification["page_published_at"] = None
                verification["date_corroborated"] = False
            if not verification["topic_match"]:
                # Verification is evidence, not a truth oracle: retain the
                # result and its diagnostic, but do not let a fresh date make
                # a page that failed the on-page topic check outrank matches.
                before = result.score_breakdown.get("relevance", 0.0)
                result.score_breakdown["relevance"] = round(
                    before * _NEWS_TOPIC_MISMATCH_FACTOR, 4)
                verification["ranking_adjustment"] = {
                    "reason": "verified_topic_mismatch",
                    "relevance_before": before,
                    "relevance_after": result.score_breakdown["relevance"],
                }
                result.freshness_gated = relevance_gate(
                    result.score_breakdown,
                    floor=getattr(s, "relevance_gate_floor", 0.30),
                    neutral=s.neutral_freshness,
                )
                result.score = combine(result.score_breakdown, weights)
            result.news_verification = verification
        # Re-sort so a corrected/verified date is reflected in the ordering.
        results.sort(key=lambda r: (-r.score, r.url))


def _default_synonyms() -> Dict[str, List[str]]:
    return DEFAULT_SYNONYMS


def _date_confidence(hits) -> str:
    """The strongest publication-date evidence across a group's hits.

    Page metadata (JSON-LD / article meta) is high; a feed pubDate or a
    ``<time>`` tag is medium; a snippet/URL heuristic is low. This is a
    heuristic label for the caller, not a calibrated probability.
    """
    best = ""
    rank = {"": 0, "low": 1, "medium": 2, "high": 3}
    for h in hits:
        if not h.published_at:
            continue
        evidence = str(h.raw.get("date_evidence") or "")
        if evidence.startswith(("jsonld:", "meta:article", "meta:og:article")):
            level = "high"
        elif evidence.startswith(("rss:", "time:")):
            level = "medium"
        elif evidence:
            level = "low"
        else:
            level = "low"
        if rank[level] > rank[best]:
            best = level
    return best


def _summarize(question: str, results: List[RankedResult], outcomes: List[Any],
               reason: str, filter_report: Dict[str, Any]) -> str:
    """One honest sentence about what this search produced.

    Agents can parse `outcomes` for detail; the summary exists so a caller
    that only reads one field still learns whether results are complete,
    degraded, filtered, or absent — and why.
    """
    failed = sorted({o.engine for o in outcomes if o.status in ("failed", "skipped")})
    served = sorted({o.engine for o in outcomes if o.status == "results"})
    if reason == "none":
        text = f"{len(results)} results from {', '.join(served) or 'search engines'}"
        if failed:
            text += f"; degraded: {', '.join(failed)} failed or were skipped"
        return text
    if reason == "low_coverage":
        return (f"{len(results)} results, but they do not address the question; "
                f"treat them as generic filler, not evidence")
    if reason == "filtered_out":
        dropped = filter_report.get("dropped", 0)
        non_public = filter_report.get("non_public_dropped", 0)
        return (f"no results left after filtering ({dropped} dropped by filters, "
                f"{non_public} non-public URLs removed)")
    if reason == KIND_BUDGET_EXHAUSTED:
        return "search budget exhausted before any results were returned"
    if reason == "engines_failed":
        detail = ", ".join(f"{o.engine}: {o.kind}" for o in outcomes
                           if o.status in ("failed", "skipped"))
        return f"search failed: no engine produced results ({detail})"
    return "no results: every engine answered with zero hits"


# Marketing and navigation copy that matches query terms while answering
# nothing. Matched case-insensitively against a candidate snippet.
_BOILERPLATE_RE = re.compile(
    r"\b(find out|find .{0,30}information|learn more|read more|welcome to|"
    r"official (site|website)|sign in|log in|sign up|all rights reserved|"
    r"we use cookies|cookie policy|privacy policy|terms of (use|service)|"
    r"skip to (main )?content|toggle navigation|breadcrumb|you are here)\b",
    re.IGNORECASE,
)
# A figure is what a pricing/rate/date question is actually asking for.
_FIGURE_RE = re.compile(r"\d[\d,.]*\s*(%|percent|\$|€|£|₹|usd|inr|bn|billion|mn|million|k)?")
_FACTOID_RE = re.compile(
    r"\b(price|pricing|fee|fees|rate|rates|cost|costs|cpm|rpm|how much|"
    r"market size|benchmark|conversion rate|percentage|percent|"
    r"released?|release date|announced?|launch(ed)?)\b",
    re.IGNORECASE,
)


def _best_snippet(hits, question: str) -> str:
    """The candidate snippet that actually speaks to the query.

    Choosing the longest snippet preferred generic site copy -- "Find Stripe
    fees and pricing information", "Python was created in the early 1990s" --
    over the passage carrying the rate or the date, because boilerplate is
    verbose and answers are terse. That produced results whose URL was right
    and whose evidence was unquotable.

    Raw term count is not sufficient either: marketing copy tends to contain
    *more* query words than the answer does. So candidates are scored on term
    coverage and density, penalised for boilerplate, and credited for
    carrying a figure when the question asks for one.
    """
    wanted = {t for t in term_set(question) if len(t) > 2}
    candidates = [h.snippet for h in hits if h.snippet]
    if not candidates:
        return ""
    if not wanted:
        return max(candidates, key=len)

    factoid = bool(_FACTOID_RE.search(question or ""))

    def score(snippet: str) -> float:
        low = snippet.casefold()
        covered = sum(1 for t in wanted if t in low)
        tokens = max(1, len(low.split()))
        density = covered / tokens
        value = covered + density
        if _BOILERPLATE_RE.search(snippet):
            value -= 2.0
        if factoid and _FIGURE_RE.search(snippet):
            value += 0.75
        return value

    best = max(candidates, key=score)
    # Nothing matched any query term, so coverage is not a usable signal.
    # Fall back to the longest candidate rather than picking arbitrarily:
    # an uninformative choice should still be a deterministic one.
    if not any(t in best.casefold() for t in wanted):
        return max(candidates, key=len)
    return best


_NUM_RE = re.compile(
    r"(?<!\w)(\d[\d,]*(?:\.\d+)?)\s*"
    r"(percent|per\s+cent|%|usd|inr|eur|gbp|\$|€|£|₹|"
    r"billion|bn|million|mm|mn|thousand|k|crore|lakh)?",
    re.IGNORECASE,
)
_UNIT_CANON = {
    "": "count", "%": "percent", "percent": "percent", "per cent": "percent",
    "$": "usd", "usd": "usd", "€": "eur", "eur": "eur",
    "£": "gbp", "gbp": "gbp", "₹": "inr", "inr": "inr",
    "bn": "billions", "billion": "billions",
    "mn": "millions", "mm": "millions", "million": "millions",
    "k": "thousands", "thousand": "thousands",
    "crore": "crores", "lakh": "lakhs",
}


def _claims(text: str) -> Dict[str, float]:
    """Numbers found in *text*, keyed by canonical unit. Best value per unit."""
    found: Dict[str, float] = {}
    for raw, unit in _NUM_RE.findall(text or ""):
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        key = _UNIT_CANON.get((unit or "").strip().casefold(), "count")
        found.setdefault(key, value)
    return found


def _materially_different(a: float, b: float) -> bool:
    """True when two figures differ by more than rounding or restatement."""
    if a == b:
        return False
    high, low = max(abs(a), abs(b)), min(abs(a), abs(b))
    if low == 0:
        return True
    return (high - low) / low > 0.05


def conflict_report(response: "SearchResponse") -> Dict[str, Any]:
    """Disagreements between sources in this result set, with both sides kept.

    Returns ``{"conflicts": [...], "sufficiency": {...}}``. Every conflict
    entry names both sources, both values, and both dates, so a consumer can
    present the disagreement rather than hide it. The detector is lexical and
    says so; it never decides which side is correct.
    """
    by_unit: Dict[str, List[Dict[str, Any]]] = {}
    for r in response.results:
        for unit, value in _claims(f"{r.title} {r.snippet}").items():
            by_unit.setdefault(unit, []).append({
                "value": value, "url": r.url, "domain": domain_of(r.url),
                "title": r.title, "published_at": r.published_at,
                "date_status": r.date_status,
            })

    conflicts: List[Dict[str, Any]] = []
    for unit, entries in by_unit.items():
        # Only compare across distinct sources: one page restating itself is
        # not a disagreement.
        domains = {e["domain"] for e in entries}
        if len(domains) < 2:
            continue
        distinct: List[Dict[str, Any]] = []
        for e in entries:
            # Keep a value only when it differs materially from every value
            # already kept: two sources stating the same figure are agreement,
            # not conflict.
            if all(_materially_different(e["value"], d["value"])
                   for d in distinct):
                distinct.append(e)
        if len(distinct) < 2:
            continue
        values = sorted({d["value"] for d in distinct})
        conflicts.append({
            "unit": unit,
            "values": values,
            "sources": distinct,
            "spread_ratio": round(max(values) / min(values), 4)
            if min(values) else None,
            "detection": "lexical",
            "confidence": "heuristic",
            "note": ("numeric disagreement detected by comparing figures that "
                     "share a unit; not a judgement of which source is correct"),
        })

    domains = {domain_of(r.url) for r in response.results}
    dated = sum(1 for r in response.results if r.date_status == "known")
    sufficiency: Dict[str, Any] = {
        "independent_domains": len(domains),
        "results": len(response.results),
        "dated_results": dated,
    }
    # A single weak source must not be rendered as a confident number.
    if len(domains) < 2:
        sufficiency["label"] = "insufficient"
        sufficiency["note"] = ("fewer than two independent domains; treat any "
                               "figure as assumed, not established")
    elif dated == 0:
        sufficiency["label"] = "undated"
        sufficiency["note"] = ("multiple sources but no publication dates; "
                               "freshness of the evidence is unknown")
    else:
        sufficiency["label"] = "sourced"
    return {"conflicts": conflicts, "sufficiency": sufficiency}


def _report_rerank(response: "SearchResponse") -> Dict[str, Any]:
    try:
        return response.filters.get("report", {}).get("rerank") or {}
    except AttributeError:
        return {}


def degradation_report(response: "SearchResponse") -> Dict[str, Any]:
    """Whether this result set is trustworthy, and why not.

    An engine that is circuit-open or failed does not reduce the *count* of
    results -- another engine fills the slots -- so a caller sees a full,
    healthy-looking top-5 that was actually assembled by a substitute. The
    substitute is typically an entity-matching index, which answers "what is
    this word" rather than the question, which is how a demand-validation
    query returns pizza restaurants.

    This is computed from engine outcomes, so it is a fact about what
    happened, not an estimate of quality.
    """
    served = sorted({o.engine for o in response.outcomes if o.status == "results"})
    impaired: List[str] = []
    reasons: List[str] = []
    for o in response.outcomes:
        if o.status in ("failed", "skipped"):
            impaired.append(o.engine)
            label = o.kind or o.status
            detail = f"{o.engine}: {label}"
            if o.detail:
                detail += f" ({o.detail})"
            reasons.append(detail)
    degraded = bool(impaired)
    # Filler risk: results arrived only because a primary engine was impaired,
    # and the surviving engine is a substitute rather than a general web index.
    filler_risk = degraded and bool(served) and served != sorted(
        {o.engine for o in response.outcomes})
    site_scope: Dict[str, Any] = {}
    try:
        site_scope = (response.filters.get("query_plan", {}).get("verification", {})
                      .get("site_scope") or {})
    except AttributeError:
        site_scope = {}
    report: Dict[str, Any] = {
        "degraded": degraded,
        "engines_served": served,
        "engines_impaired": sorted(set(impaired)),
        "reasons": reasons,
        "filler_risk": filler_risk,
        "site_scope_outcome": site_scope.get("outcome", "not_applicable"),
        "site_scopes": list(site_scope.get("scopes", [])),
        "wildcard_site_scopes": list(site_scope.get("wildcard_scopes", [])),
        "rerank": _report_rerank(response),
    }
    if degraded:
        report["summary"] = (
            "result set assembled with "
            f"{len(set(impaired))} of {len({o.engine for o in response.outcomes})} "
            "engines impaired; treat coverage as partial"
        )
    return report


def to_artifacts(response: SearchResponse, question: str) -> List[Artifact]:
    """Legacy shape: one `Artifact` per ranked result, provenance attached."""
    backend_label = "search:" + "+".join(sorted({o.engine for o in response.outcomes if o.status == "results"})
                                        or ["none"])
    out: List[Artifact] = []
    # The legacy `search()` path returns bare artifacts, so degradation has to
    # ride along on each one. Without it an integration cannot tell a healthy
    # result set from one assembled by a fallback after an engine tripped.
    degradation = degradation_report(response)
    evidence = conflict_report(response)
    for rank, r in enumerate(response.results, start=1):
        # `published_at` alone is not auditable: a caller cannot tell whether
        # the date came from a provider field, was parsed out of a snippet, or
        # was guessed from the URL path. The evidence and the kind travel with
        # it, so every non-null date that affects freshness is traceable.
        metadata: Dict[str, Any] = {
            "query": question, "rank": rank, "score": r.score,
            "published_at": r.published_at,
            "date_status": r.date_status,
        }
        if r.snippet:
            metadata["snippet"] = r.snippet
        if r.date_evidence:
            metadata["date_evidence"] = r.date_evidence
        if r.date_kind:
            metadata["date_kind"] = r.date_kind
        if r.modified_at:
            metadata["modified_at"] = r.modified_at
        if degradation["degraded"]:
            metadata["degraded"] = True
            metadata["degradation"] = degradation
        provenance: Dict[str, Any] = {
            "engines": r.engines,
            "engine_ranks": r.engine_ranks,
            "canonical_url": r.canonical_url,
            "score_breakdown": r.score_breakdown,
            "queries": r.queries,
            "merged_from": r.merged_from,
            "security_flags": r.security_flags,
            "date_status": r.date_status,
            "date_evidence": r.date_evidence,
            "date_kind": r.date_kind,
            # A revision stamp is reported separately and is never promoted to
            # a publication date; keeping both lets a consumer see the
            # difference instead of inferring it.
            "modified_at": r.modified_at,
            "degradation": degradation,
            "conflicts": evidence["conflicts"],
            "sufficiency": evidence["sufficiency"],
        }
        out.append(Artifact(
            title=r.title,
            url=r.url,
            source="web-search",
            kind="search_result",
            content=r.snippet,
            metadata=metadata,
            retrieval_method=backend_label,
            discovered_from=f"search:{question}",
            provenance=provenance,
        ))
    return out


__all__ = ["SearchEngine", "to_artifacts"]

__all__ = ["SearchEngine", "to_artifacts"]
