# -*- coding: utf-8 -*-
"""Conservative, configurable policies for public search providers.

These are IraLens pacing defaults, not claims about a provider's published
quota. The caller supplies no search API key. The public Marginalia key is a
provider-published literal, not an operator credential.
"""
from __future__ import annotations

import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Mapping, Optional

from .errors import OperationTimeoutError

KIND_BUDGET_EXHAUSTED = "budget_exhausted"
BUDGET_SEARCH = "search"
BUDGET_PROVIDER = "provider"
DETAIL_PROVIDER_BUDGET = "provider_budget_exhausted"


DEFAULT_PROVIDER_INTERVALS: Dict[str, float] = {
    "bing": 0.5, "duckduckgo": 1.0, "mojeek": 2.0,
    "marginalia": 2.0, "mwmbl": 1.0, "brave-web": 2.0,
    "google-web": 2.0, "searxng": 1.0,
}
DEFAULT_PROVIDER_CONCURRENCY: Dict[str, int] = {
    "bing": 2, "duckduckgo": 1, "mojeek": 1, "marginalia": 1,
    "mwmbl": 2, "brave-web": 1, "google-web": 1, "searxng": 2,
}
DEFAULT_PROVIDER_TIMEOUTS: Dict[str, float] = {
    "bing": 15.0, "duckduckgo": 10.0, "mojeek": 8.0,
    "marginalia": 8.0, "mwmbl": 12.0, "brave-web": 10.0,
    "google-web": 10.0,
}
# These providers are unreliable or share a public quota: a timeout should
# fail over instead of retrying the same endpoint three times. Other engines
# use the global retry policy (which still never retries CAPTCHA/429).
DEFAULT_PROVIDER_RETRIES: Dict[str, int] = {
    "bing": 2, "duckduckgo": 1, "mwmbl": 2, "mojeek": 1,
    "marginalia": 1, "brave-web": 1, "google-web": 1, "searxng": 1,
}

_SEARCH_DEADLINE: ContextVar[Optional[float]] = ContextVar("iralens_search_deadline", default=None)
_SEARCH_BUDGET_SCOPE: ContextVar[str] = ContextVar("iralens_search_budget_scope", default=BUDGET_SEARCH)


@contextmanager
def search_deadline(deadline: Optional[float], *, scope: str = BUDGET_SEARCH) -> Iterator[None]:
    """Expose a query or provider's remaining budget without mutating shared context."""
    token = _SEARCH_DEADLINE.set(deadline)
    scope_token = _SEARCH_BUDGET_SCOPE.set(scope)
    try:
        yield
    finally:
        _SEARCH_BUDGET_SCOPE.reset(scope_token)
        _SEARCH_DEADLINE.reset(token)


def remaining_search_seconds() -> Optional[float]:
    deadline = _SEARCH_DEADLINE.get()
    return None if deadline is None else max(0.0, deadline - time.monotonic())


def budget_scope(exc: Optional[BaseException] = None) -> str:
    if exc is not None and getattr(exc, "detail", "") == DETAIL_PROVIDER_BUDGET:
        return BUDGET_PROVIDER
    return _SEARCH_BUDGET_SCOPE.get() if exc is None else BUDGET_SEARCH


def budget_exhausted(scope: str = BUDGET_SEARCH, message: str = "search budget exhausted") -> OperationTimeoutError:
    return OperationTimeoutError(message, detail=(DETAIL_PROVIDER_BUDGET if scope == BUDGET_PROVIDER
                                                  else KIND_BUDGET_EXHAUSTED))


def policy_mapping(raw: Any, defaults: Mapping[str, Any], *, integer: bool = False) -> Dict[str, Any]:
    """Read config dicts or `name=value,name=value`; retain unspecified defaults."""
    result: Dict[str, Any] = dict(defaults)
    if isinstance(raw, str):
        parsed = {}
        for part in raw.split(","):
            key, sep, value = part.partition("=")
            if sep and key.strip():
                parsed[key.strip()] = value.strip()
        raw = parsed
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            try:
                number = int(value) if integer else float(value)
                if not math.isfinite(number) or number < 0:
                    continue
                result[str(key).strip().lower()] = number
            except (TypeError, ValueError, OverflowError):
                continue
    return result


def provider_timeout(name: str, context: Any = None) -> float:
    """A per-provider cap, never exceeding the caller's active fair slice."""
    config = getattr(context, "config", None)
    global_value = config_value(config, "search_timeout_seconds", 45)
    overrides = config_value(config, "search_provider_timeouts", None)
    try:
        global_seconds = max(0.001, float(global_value))
    except (TypeError, ValueError, OverflowError):
        global_seconds = 45.0
    values = policy_mapping(overrides, DEFAULT_PROVIDER_TIMEOUTS)
    try:
        provider_seconds = max(0.001, float(values.get(name, global_seconds)))
    except (TypeError, ValueError, OverflowError):
        provider_seconds = global_seconds
    remaining = remaining_search_seconds()
    if remaining is not None:
        if remaining <= 0:
            raise budget_exhausted(budget_scope())
        return min(global_seconds, provider_seconds, remaining)
    return min(global_seconds, provider_seconds)


def lane_timeout_seconds(context: Any = None, key: str = "news_lane_timeout_seconds",
                         default: float = 6.0) -> float:
    """A per-lane seconds budget from settings/config, defaulting safely."""
    raw = config_value(getattr(context, "config", None), key, default)
    try:
        seconds = float(raw)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(seconds) or seconds <= 0:
        return default
    return seconds


def lane_deadline(context: Any = None, key: str = "news_lane_timeout_seconds",
                  default: float = 6.0) -> float:
    """Monotonic deadline for one lane's work, from its configured budget."""
    return time.monotonic() + lane_timeout_seconds(context, key=key, default=default)


def is_budget_error(exc: BaseException) -> bool:
    return getattr(exc, "detail", "") in (KIND_BUDGET_EXHAUSTED, DETAIL_PROVIDER_BUDGET)


def bounded_fetch_timeout(cap: float, deadline: float, *, margin: float = 0.25) -> float:
    """Clamp a fetch timeout to a lane deadline and the remaining search budget.

    Raises the typed budget_exhausted error when either budget is already
    spent, so a lane aborts before starting work it cannot finish instead of
    compounding waits (the P1 pattern, generalized to every news sub-lane).
    """
    remaining = remaining_search_seconds()
    if remaining is not None and remaining <= margin:
        raise budget_exhausted(budget_scope())
    lane_left = deadline - time.monotonic()
    if lane_left <= margin:
        raise budget_exhausted(budget_scope(), "news lane deadline exhausted")
    bound = min(float(cap), lane_left)
    if remaining is not None:
        bound = min(bound, remaining - margin)
    return bound


def config_value(config: Any, key: str, default: Any) -> Any:
    """A Config or a simple test context dictionary both implement get()."""
    if config is None:
        return default
    try:
        return config.get(key, default)
    except (AttributeError, TypeError):
        return getattr(config, key, default)
