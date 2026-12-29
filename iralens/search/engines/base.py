# -*- coding: utf-8 -*-
"""Backend contract for the search subsystem.

A backend turns (query, filters, limit) into normalized `SearchHit`s, or raises
a IraLensError subclass that the fallback layer classifies. Each backend
declares how it handles each filter:

  native      - the engine applies it (URL param or API argument)
  emulated    - applied through a query operator such as site: or filetype:
  post_filtered - applied to the returned hits by the engine layer (always
                  correct; may return fewer than `limit`)
  unsupported - not applied at all; reported to the caller, never silent

Backends never write to the cache and never read the user's session state.
"""

from __future__ import annotations

import json
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, Dict, List

from ...reliability import classify_block
from ...search.schema import SearchFilters, SearchHit

#: The browser engine is one shared subprocess with a single "current page".
#: navigate + read must be atomic, or concurrent query variants would
#: interleave their navigations and read each other's pages.
_NAV_LOCK = threading.Lock()

NATIVE = "native"
EMULATED = "emulated"
POST = "post_filtered"
UNSUPPORTED = "unsupported"


def active_filters(filters: SearchFilters) -> Dict[str, Any]:
    """Filter name -> value, for filters that are set."""
    out: Dict[str, Any] = {}
    if filters.date_from:
        out["date_from"] = filters.date_from
    if filters.date_to:
        out["date_to"] = filters.date_to
    if filters.include_domains:
        out["include_domains"] = list(filters.include_domains)
    if filters.exclude_domains:
        out["exclude_domains"] = list(filters.exclude_domains)
    if filters.file_type:
        out["file_type"] = filters.file_type
    if filters.language:
        out["language"] = filters.language
    if filters.region:
        out["region"] = filters.region
    return out


class SearchBackend(ABC):
    """One search engine. Subclasses set `name` and `handled` (filter -> mode)."""

    name: str = ""
    #: filter name -> mode, for filters this backend knows how to handle.
    handled: Dict[str, str] = {}

    def filter_modes(self, filters: SearchFilters) -> Dict[str, str]:
        modes: Dict[str, str] = {}
        for key in active_filters(filters):
            modes[key] = self.handled.get(key, UNSUPPORTED)
        return modes

    def build_query(self, query: str, filters: SearchFilters) -> str:
        """Query text sent to the engine (may include operators)."""
        return query

    @abstractmethod
    def search(self, query: str, filters: SearchFilters, limit: int, context: Any,
               *, offset: int = 0) -> List[SearchHit]:
        """Return normalized hits. Raise a IraLensError on failure.

        `offset` is the pagination primitive: how many results to skip. A
        backend that cannot paginate must say so (see `paginated`) rather
        than silently returning the same first page again.
        """

    #: Whether this backend can actually skip `offset` results. A backend
    #: that cannot must report False so the caller knows the page is a
    #: repeat instead of mistaking it for new ground.
    paginated: bool = False

    #: An optional command-line prerequisite (e.g. a bridge CLI). When it
    #: is missing the backend is *not configured* — which is different from
    #: *failing*, and must not be reported as a degraded engine.
    requires_command: str = ""

    def availability(self) -> tuple:
        """(available, reason). A not-configured backend reports False."""
        if self.requires_command:
            import shutil

            if not shutil.which(self.requires_command):
                return False, f"{self.requires_command} is not installed"
        return True, ""


def as_html(raw: Any) -> str:
    """Normalize engine.evaluate_js() output to a string of HTML."""
    if isinstance(raw, dict):
        for key in ("result", "value", "html"):
            if isinstance(raw.get(key), str):
                return raw[key]
        return json.dumps(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith('"') and text.endswith('"'):
            try:
                decoded = json.loads(text)
                if isinstance(decoded, str):
                    return decoded
            except json.JSONDecodeError:
                pass
        return raw
    return "" if raw is None else str(raw)


def fetch_rendered_html(context: Any, url: str, timeout: float) -> str:
    """Navigate the shared browser engine and return the rendered document HTML.

    Serialized on a process-wide lock: the engine holds one current page, so
    two navigations may not interleave even when query variants run in
    parallel threads.
    """
    engine = context.engine()
    with _NAV_LOCK:
        # Search-engine walls are classified as provider failures, not user
        # handoffs: there is no owning read operation to resume here.
        engine.navigate(url, wait_until="domcontentloaded", timeout=timeout, handoff="off")
        return as_html(engine.evaluate_js("document.documentElement.outerHTML"))


def fetch_serp_html(context: Any, url: str, timeout: float,
                    diagnostics: Any = None) -> str:
    """SERP HTML for one URL: direct HTTP first, rendered engine as fallback.

    free engines fetch results pages directly over SSRF-safe HTTP, so
    search works with no browser engine installed. The rendered engine is a
    fallback for bot walls and layout that needs JavaScript — if it is not
    installed, the direct transport's result (or error) is what the engine
    layer classifies.

    A policy block (SSRF / invalid URL) is never routed around: it propagates
    immediately instead of being retried through another transport.

    The `search_stealth_enabled` setting (when the context carries a config)
    opts the direct fetch into curl_cffi impersonation; without the optional
    backend the fetch layer falls back and records it in `diagnostics`.
    """
    from ...errors import RateLimitedError, SecurityBlockedError
    from ...fetch import fetch_search_page

    stealth = None
    config = getattr(context, "config", None)
    if config is not None:
        try:
            from ...settings import Settings

            stealth = bool(Settings.from_config(config).search_stealth_enabled)
        except Exception:
            stealth = None
    deadline = time.monotonic() + max(0.001, timeout)
    try:
        html = fetch_search_page(url, timeout=timeout, stealth=stealth,
                                 diagnostics=diagnostics)
    except (ValueError, SecurityBlockedError, RateLimitedError):
        raise
    except Exception as direct_exc:
        if time.monotonic() >= deadline:
            raise direct_exc from None
        try:
            return fetch_rendered_html(context, url, max(0.001, deadline - time.monotonic()))
        except (ValueError, SecurityBlockedError):
            raise
        except Exception:
            # The direct error is the primary transport failure (and what the
            # engine layer classifies); the fallback's failure is not its cause.
            raise direct_exc from None
    # A block page through the direct transport is exactly when a rendered
    # browser has the best chance (JS challenges); give it one try.
    if classify_block(html or "") and time.monotonic() < deadline:
        try:
            rendered = fetch_rendered_html(context, url, max(0.001, deadline - time.monotonic()))
            return rendered
        except Exception:
            return html
    return html
