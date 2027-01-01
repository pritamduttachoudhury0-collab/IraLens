# -*- coding: utf-8 -*-
"""Engine fallback chain.

For one query, engines are tried in order until `min_engines` of them return
results and the optional quality predicate says the candidate pool is useful,
or the chain runs out. Without a predicate the legacy minimum-results rule
applies. Each failed or empty engine is recorded with a classified reason and
a `fallbacks` entry, so
the caller can tell "engine blocked" apart from "query has no results".

Retries apply only to transient failures. Captcha and rate-limit signals are
not retried, because retrying them makes the block worse.
"""

from __future__ import annotations

import inspect
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import ExitStack
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable, Dict, List, Mapping

from ..errors import OperationTimeoutError, SourceUnavailableError
from ..provider_policy import (BUDGET_PROVIDER, BUDGET_SEARCH, budget_exhausted, budget_scope,
                               search_deadline)
from ..reliability import (
    KIND_BUDGET_EXHAUSTED,
    KIND_EMPTY,
    KIND_OK,
    CircuitBreaker,
    ProviderPacer,
    RetryPolicy,
    call_with_retries,
    failure_kind,
    is_transient,
)
from typing import Optional

from .engines.base import SearchBackend
from .schema import EngineOutcome, SearchFilters, SearchHit


KIND_CIRCUIT_OPEN = "circuit_open"


@dataclass
class ChainResult:
    hits: List[SearchHit] = field(default_factory=list)
    outcomes: List[EngineOutcome] = field(default_factory=list)
    fallbacks: List[Dict[str, str]] = field(default_factory=list)
    succeeded: List[str] = field(default_factory=list)


def _accepts_offset(backend: Any) -> bool:
    """Whether `backend.search` accepts the `offset` keyword.

    Third-party backends written against the older four-argument contract
    must keep working; they simply cannot paginate.
    """
    try:
        sig = inspect.signature(backend.search)
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        return False
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return "offset" in params


def _run_backend(backend: SearchBackend, query: str, filters: SearchFilters, limit: int,
                 context: Any, offset: int = 0) -> Any:
    """One backend call; a named function so retries can be partially applied."""
    if offset and not _accepts_offset(backend):
        raise SourceUnavailableError(
            f"{getattr(backend, 'name', backend)}: cannot paginate (no offset support)")
    if _accepts_offset(backend):
        return backend.search(backend.build_query(query, filters), filters, limit, context,
                              offset=offset)
    return backend.search(backend.build_query(query, filters), filters, limit, context)


def _pending_eligible(pending: List[str], breaker: Optional[CircuitBreaker]) -> int:
    if breaker is None:
        return len(pending)
    count = 0
    for name in pending:
        try:
            if breaker.state(name) != "open":
                count += 1
        except Exception:  # optional/custom breaker: assume the lane can serve
            count += 1
    return count


def _scope(slot: Optional[float], global_deadline: Optional[float]) -> str:
    return BUDGET_PROVIDER if slot is not None and global_deadline is not None and slot < global_deadline else BUDGET_SEARCH


def _invoke(fn: Callable[[], Any], deadline: Optional[float], scope: str,
            release: Optional[Callable[[], None]] = None) -> Any:
    """Bound even third-party backends that ignore timeout/context arguments.

    The daemon worker owns any acquired provider slot until it actually exits;
    abandoning a call never permits a second simultaneous request to that lane.
    Built-in transports also receive the deadline and can stop cooperatively.
    """
    if deadline is None:
        try:
            return fn()
        finally:
            if release is not None:
                release()
    if time.monotonic() >= deadline:
        if release is not None:
            release()
        raise budget_exhausted(scope)
    future: Future = Future()
    completed: List[Optional[float]] = [None]
    ctx = copy_context()

    def work() -> None:
        value = None
        error = None
        try:
            with search_deadline(deadline, scope=scope):
                value = fn()
        except BaseException as exc:
            error = exc
        finally:
            completed[0] = time.monotonic()
            if release is not None:
                try:
                    release()
                except BaseException as exc:
                    if error is None:
                        error = exc
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(value)

    try:
        threading.Thread(target=ctx.run, args=(work,), name="iralens-search-provider", daemon=True).start()
    except BaseException:
        if release is not None:
            release()
        raise
    def expired() -> OperationTimeoutError:
        return budget_exhausted(scope, "provider time slice exhausted; reserving time for fallback"
                                if scope == BUDGET_PROVIDER else "search budget exhausted")

    try:
        value = future.result(timeout=max(0.0, deadline - time.monotonic()))
    except FutureTimeout:
        if future.done() and completed[0] is not None and completed[0] <= deadline:
            return future.result()  # a backend itself raised TimeoutError before the deadline
        raise expired() from None
    except Exception:
        if completed[0] is not None and completed[0] > deadline:
            raise expired() from None
        raise
    if completed[0] is not None and completed[0] > deadline:
        raise expired()
    return value


def run_chain(
    query: str,
    filters: SearchFilters,
    limit: int,
    chain: List[str],
    backends: Mapping[str, SearchBackend],
    context: Any,
    *,
    min_engines: int,
    policy: RetryPolicy,
    breaker: Optional[CircuitBreaker] = None,
    site_gate: Optional[Any] = None,
    sleep=None,
    offset: int = 0,
    pacer: Optional[ProviderPacer] = None,
    provider_retries: Optional[Dict[str, int]] = None,
    deadline: Optional[float] = None,
    stop_when: Optional[Callable[[List[SearchHit], List[str]], bool]] = None,
) -> ChainResult:
    result = ChainResult()
    pending = list(chain)
    minimum = max(1, min_engines)
    while pending:
        # Preserve the legacy minimum-provider behavior for callers that do
        # not supply a quality predicate. SearchEngine supplies one so a
        # syntactically successful but irrelevant SERP does not terminate the
        # fallback chain.
        if len(result.succeeded) >= minimum:
            if stop_when is None or stop_when(result.hits, result.succeeded):
                break
        name = pending.pop(0)
        backend = backends[name]
        if deadline is not None and time.monotonic() >= deadline:
            result.outcomes.append(EngineOutcome(
                engine=name, status="skipped", kind=KIND_BUDGET_EXHAUSTED,
                detail="search budget exhausted before this provider", attempts=0, budget_scope=BUDGET_SEARCH,
            ))
            _record_switch(result, name, pending, KIND_BUDGET_EXHAUSTED)
            continue
        started = time.monotonic()
        slot = None
        if deadline is not None:
            remaining = max(0.0, deadline - started)
            eligible = 1 + _pending_eligible(pending, breaker)
            slot = deadline if eligible == 1 else started + remaining / eligible
        scope = _scope(slot, deadline)
        try:
            # Filter declarations are adapter code too; bound them so a
            # malformed third-party implementation cannot stall the chain.
            modes = _invoke(partial(backend.filter_modes, filters), slot, scope)
        except Exception as exc:
            kind = failure_kind(exc)
            if kind == KIND_BUDGET_EXHAUSTED and deadline is not None and time.monotonic() >= deadline:
                scope = BUDGET_SEARCH
            if breaker is not None and kind != KIND_BUDGET_EXHAUSTED:
                breaker.record_failure(name, kind=kind)
            result.outcomes.append(EngineOutcome(
                engine=name, status="skipped" if kind == KIND_BUDGET_EXHAUSTED else "failed",
                kind=kind, attempts=0, budget_scope=scope if kind == KIND_BUDGET_EXHAUSTED else "",
                detail=str(getattr(exc, "detail", "") or exc)[:300],
            ))
            _record_switch(result, name, pending, kind)
            continue
        if deadline is not None and time.monotonic() >= deadline:
            result.outcomes.append(EngineOutcome(
                engine=name, status="skipped", kind=KIND_BUDGET_EXHAUSTED, filter_modes=modes,
                detail="search budget exhausted before this provider", attempts=0, budget_scope=BUDGET_SEARCH,
            ))
            _record_switch(result, name, pending, KIND_BUDGET_EXHAUSTED)
            continue
        if breaker is not None and not breaker.allow(name):
            result.outcomes.append(EngineOutcome(
                engine=name, status="skipped", kind=KIND_CIRCUIT_OPEN, filter_modes=modes,
                detail="engine skipped after repeated failures; retrying after cooldown", attempts=0,
            ))
            _record_switch(result, name, pending, KIND_CIRCUIT_OPEN)
            continue
        attempts = [0]
        retry_limit = (provider_retries or {}).get(name, policy.max_attempts)
        effective_policy = RetryPolicy(max(1, min(policy.max_attempts, retry_limit)),
                                       policy.base_delay_seconds, policy.max_delay_seconds)
        try:
            def _pace(n, _slot=slot):
                if pacer is None:
                    return
                wait_until = getattr(pacer, "wait_until", None)
                if _slot is not None and callable(wait_until):
                    wait_until(n, _slot)
                else:
                    pacer.wait(n)

            def _call_backend(b=backend, n=name, _slot=slot, _scope=scope, _attempts=attempts, _pace=_pace):
                def invoke(_slot=_slot, _scope=_scope, _attempts=_attempts):
                    if _slot is not None and time.monotonic() >= _slot:
                        raise budget_exhausted(_scope)
                    _attempts[0] += 1
                    return _run_backend(b, query, filters, limit, context, offset)

                stack = ExitStack()
                try:
                    if site_gate is not None:
                        guard_until = getattr(site_gate, "guard_until", None)
                        guard = (guard_until(n, _slot) if _slot is not None and callable(guard_until)
                                 else site_gate.guard(n))
                        stack.enter_context(guard)
                    _pace(n)
                    if _slot is not None and time.monotonic() >= _slot:
                        raise budget_exhausted(_scope)
                    if _slot is None:
                        return _invoke(invoke, None, _scope)
                    # The worker owns the gate if it outlives its time slice.
                    release = stack.pop_all().close if site_gate is not None else None
                    return _invoke(invoke, _slot, _scope, release)
                finally:
                    stack.close()

            def _retry_sleep(delay, _slot=slot, _scope=scope):
                if _slot is not None and time.monotonic() + delay >= _slot:
                    raise budget_exhausted(_scope, "search budget exhausted before retry" if _scope == BUDGET_SEARCH
                                           else "provider time slice exhausted before retry; reserving time for fallback")
                (sleep or time.sleep)(delay)

            def _should_retry(exc, _slot=slot):
                if (isinstance(exc, OperationTimeoutError) and _slot is not None
                        and _slot - time.monotonic() <= 0.01):
                    return False
                return is_transient(exc)

            hits, _invocations = call_with_retries(
                _call_backend,
                effective_policy,
                should_retry=_should_retry,
                sleep=_retry_sleep,
            )
        except Exception as exc:  # classified below; the chain must keep going
            kind = failure_kind(exc)
            outcome_scope = ""
            if kind == KIND_BUDGET_EXHAUSTED:
                outcome_scope = BUDGET_PROVIDER if budget_scope(exc) == BUDGET_PROVIDER else scope
                if deadline is not None and time.monotonic() >= deadline:
                    outcome_scope = BUDGET_SEARCH
            elif isinstance(exc, OperationTimeoutError) and slot is not None and slot - time.monotonic() <= 0.01:
                # A cooperative transport can report its own socket timeout at
                # the boundary; it is a budget event, not a retryable outage.
                kind = KIND_BUDGET_EXHAUSTED
                outcome_scope = BUDGET_SEARCH if deadline is not None and time.monotonic() >= deadline else scope
            retry_after = getattr(exc, "retry_after", None)
            if pacer is not None and retry_after is not None:
                pacer.note_retry_after(name, retry_after)
            if breaker is not None and kind != KIND_BUDGET_EXHAUSTED:
                breaker.record_failure(name, kind=kind)
            detail = str(getattr(exc, "detail", "") or getattr(exc, "message", "") or exc)[:300]
            if kind == KIND_BUDGET_EXHAUSTED:
                detail = ("provider time slice exhausted; reserving time for fallback" if outcome_scope == BUDGET_PROVIDER
                          else "search budget exhausted")
            result.outcomes.append(EngineOutcome(
                engine=name, status="skipped" if kind == KIND_BUDGET_EXHAUSTED else "failed",
                kind=kind, detail=detail, filter_modes=modes, attempts=attempts[0],
                latency_seconds=round(time.monotonic() - started, 4), retry_after=retry_after,
                budget_scope=outcome_scope,
            ))
            _record_switch(result, name, pending, kind)
            continue

        latency = round(time.monotonic() - started, 4)
        if breaker is not None:
            breaker.record_success(name, latency_seconds=latency)
            # An empty page still means the engine responded successfully.
        if not hits:
            result.outcomes.append(EngineOutcome(
                engine=name, status="empty", kind=KIND_EMPTY, filter_modes=modes,
                attempts=attempts[0], latency_seconds=latency,
            ))
            _record_switch(result, name, pending, KIND_EMPTY)
            continue

        # Degraded-parse recovery is recorded in the outcome detail so the
        # caller can distinguish full-fidelity results from fallback ones.
        detail = ("degraded_parse" if hits and all(
            isinstance(getattr(h, "raw", None), dict)
            and h.raw.get("parse_strategy") == "degraded_parse" for h in hits) else "")
        result.outcomes.append(EngineOutcome(
            engine=name, status="results", kind=KIND_OK, count=len(hits),
            detail=detail,
            filter_modes=modes, attempts=attempts[0], latency_seconds=latency,
        ))
        result.hits.extend(hits)
        result.succeeded.append(name)
    return result


def _record_switch(result: ChainResult, name: str, pending: List[str], reason: str) -> None:
    if pending:
        result.fallbacks.append({"from": name, "to": pending[0], "reason": reason})
