# -*- coding: utf-8 -*-
"""Quota-aware router: one ordered provider chain per query-shape.

    Router = per query-shape: pick ordered provider chain by (capability
    match, health, quota remaining, historical success[query-shape]), spend
    budget, merge via existing dedup/agreement, always report outcomes.

Ordering rules, in score order (deterministic ties broken by registry order):

1. quota: a provider with zero remaining in its window is dropped (the daily
   free-tier guard — a quality equalizer must never be silently exhausted);
   if dropping empties the chain, the unfiltered chain is kept so the attempt
   reports an honest failure instead of doing nothing.
2. reserved lanes (`reserved_for_hard_queries`, e.g. Google PSE) lead the
   chain for HARD shapes only — site:, non-English, long-tail. Easy queries
   never spend the small daily quota.
3. quota economy: free-tier lanes earn their spend on hard shapes and trail
   the unlimited keyless floor on easy ones.
4. capability match: for a site-shape, lanes with native `site:` handling
   lead (C-2); for date shapes, lanes with native date filters lead.
5. historical success for this shape (from QuotaTracker stats) — what has
   actually worked for this kind of query before.
6. registry order — the curated default.

The router only ORDERS names; running them is the existing chain machinery
(circuit breaker, retries, outcomes) in `iralens.search.fallback`.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from .base import NATIVE, ProviderSpec, QueryShape
from .quota import QuotaTracker
from .registry import ProviderRegistry


class Router:
    def __init__(self, registry: ProviderRegistry, quota: QuotaTracker,
                 *, enabled: bool = True, breaker: Optional[Any] = None) -> None:
        self.registry = registry
        self.quota = quota
        self.enabled = enabled
        self.breaker = breaker

    # ----------------------------------------------------------- ordering
    def order(self, chain: Sequence[str], shape: QueryShape) -> List[str]:
        if not self.enabled or not chain:
            return list(chain)
        kept = self._drop_exhausted(chain)
        scored: List[tuple] = []
        for index, name in enumerate(kept):
            scored.append((-self._score(name, shape), index, name))
        scored.sort()
        return [name for _, _, name in scored]

    def _drop_exhausted(self, chain: Sequence[str]) -> List[str]:
        kept: List[str] = []
        for name in chain:
            spec = self.registry.spec(name)
            if spec is not None and spec.quota is not None:
                if (self.quota.remaining(spec) or 0) <= 0:
                    continue
            kept.append(name)
        # Never return an empty chain: an honest attempt that fails beats a
        # silent no-op, and the caller reports the typed failure.
        return kept or list(chain)

    def _score(self, name: str, shape: QueryShape) -> float:
        record = self.registry.get(name)
        spec: Optional[ProviderSpec] = record.spec if record else None
        score = 0.0
        if self.breaker is not None:
            try:
                state = self.breaker.state(name)
                if state == "open":
                    score -= 100.0
                elif state == "half_open":
                    score -= 1.0
            except Exception:  # pragma: no cover - optional/custom breaker
                pass
        if spec is None:
            return score
        if spec.reserved_for_hard_queries:
            if shape.hard:
                score += 10.0
            else:
                score -= 10.0     # easy query: never lead, never spend
        # Quota economy: a scarce free tier earns its spend on hard shapes and
        # is conserved on easy ones, where the unlimited keyless floor leads.
        if spec.kind == "free_tier":
            score += 3.0 if shape.hard else -2.0
        elif spec.kind in ("keyless", "self_hosted") and spec.general:
            score += 1.0 if not shape.hard else 0.0
        caps = spec.capabilities
        if shape.site and caps.site == NATIVE:
            score += 5.0
        if shape.date_filter and caps.date_filter == NATIVE:
            score += 2.0
        if shape.non_english and caps.locale == NATIVE:
            score += 1.0
        rate = self.quota.success_rate(name, shape)
        if rate is not None:
            score += 2.0 * rate
        if spec.quota is not None:
            remaining = self.quota.remaining(spec)
            if remaining is not None and spec.quota.n > 0:
                score += 0.5 * (remaining / spec.quota.n)
        return score

    # ------------------------------------------------------------ health
    def record(self, provider_id: str, shape: QueryShape, ok: bool) -> None:
        self.quota.record_outcome(provider_id, shape, ok)

    def spend(self, provider_id: str) -> None:
        spec = self.registry.spec(provider_id)
        self.quota.spend(provider_id, spec)

    def diagnostics(self) -> Dict[str, Dict[str, object]]:
        """`providers: {brave: {used: 12, remaining: 1988}}` for responses."""
        return self.quota.snapshot(self.registry.specs())
