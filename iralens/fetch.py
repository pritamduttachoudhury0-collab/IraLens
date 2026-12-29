# -*- coding: utf-8 -*-
"""Direct HTTP transport for search pages and raw fetches.

`fetch_search_page` gives the free search engines a browser-independent
transport: a plain SSRF-safe HTTP GET with a response size cap and an overall
deadline. The browser engine becomes a *fallback*, not a requirement, so core
search works with no engine binary installed.

Every fetch goes through `security.safe_urlopen` (DNS-pinned, redirect-
validated, public-URL policy enforced). Response bodies are streamed in
chunks under both a byte cap and a wall-clock deadline, which defeats
slow-drip responses that send data just fast enough to never trip a per-read
timeout. HTTP failures are classified by status code instead of being
collapsed into one generic error.

This module never parses results — it returns bytes decoded to text and
classifies transport-level failures. Parsing stays in the engine modules so
it remains a pure function of the payload (fixture-testable offline).
"""

from __future__ import annotations

import inspect
import math
import os
import time
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple

from .errors import (
    ExtractionError,
    IraLensError,
    OperationTimeoutError,
    PageUnavailableError,
    RateLimitedError,
    SecurityBlockedError,
    classify_http_status,
)
from .provider_policy import budget_exhausted, budget_scope, remaining_search_seconds
from .security import (
    MAX_REDIRECTS,
    normalize_public_http_url,
    resolve_public_addresses,
    safe_urlopen,
)

#: Browser-like UA: some SERPs answer the default urllib UA with a bot wall.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_DEADLINE_SECONDS = 30
_READ_CHUNK = 64 * 1024


def read_body_with_deadline(resp, max_bytes: int, deadline: float) -> bytes:
    """Stream a response in chunks under an overall time budget and size cap.

    The socket timeout bounds any single blocking read; the deadline bounds
    the whole transfer (slow-drip protection).
    """
    chunks = []
    total = 0
    while True:
        if time.monotonic() >= deadline:
            raise OperationTimeoutError(
                "fetch exceeded its total time budget",
                hint="the server may be trickle-feeding data; retry later",
                detail="slow_response_deadline",
            )
        chunk = resp.read(_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ExtractionError(
                f"response exceeded the {max_bytes // (1024 * 1024)} MB cap",
                detail="response_too_large",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _classify_http_error(exc: urllib.error.HTTPError) -> IraLensError:
    """Map an HTTP status onto a specific, honest error (message kept short).

    Shares the taxonomy with the page-read path so a 429 is a typed
    `RateLimitedError` everywhere and the origin's `Retry-After` survives.
    """
    retry_after = None
    headers = getattr(exc, "headers", None)
    if headers is not None:
        try:
            raw = headers.get("Retry-After")
        except Exception:
            raw = None
        if raw:
            try:
                value = float(str(raw).strip())
                if math.isfinite(value) and value >= 0:
                    retry_after = value
            except (TypeError, ValueError):
                try:
                    date = parsedate_to_datetime(str(raw).strip())
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    retry_after = max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    retry_after = None
        # A number of official APIs report exhausted quotas as HTTP 403,
        # distinguished from an access denial by this structural header.
        # Treat it as a rate limit so the engine circuit can back off rather
        # than misdiagnosing it as an ordinary forbidden resource.
        try:
            remaining = headers.get("X-RateLimit-Remaining")
            reset = headers.get("X-RateLimit-Reset")
        except Exception:
            remaining = reset = None
        if exc.code == 403 and str(remaining or "").strip() == "0":
            if retry_after is None and reset:
                try:
                    retry_after = max(0.0, float(reset) - time.time())
                except (TypeError, ValueError):
                    retry_after = None
            return RateLimitedError(
                "the origin API rate limit was reached",
                hint="wait for the provider quota to reset before retrying",
                detail="http_403_rate_limited", retry_after=retry_after,
            )
    return classify_http_status(exc.code, layer="origin", retry_after=retry_after)


def _stealth_requested(explicit: Optional[bool]) -> bool:
    """Resolve the stealth opt-in: explicit argument, else the env setting."""
    if explicit is not None:
        return bool(explicit)
    return os.environ.get("IRALENS_SEARCH_STEALTH_ENABLED", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _record_stealth(diagnostics: Optional[Dict[str, Any]], *, applied: bool,
                    reason: str = "", target: str = "") -> None:
    if diagnostics is not None:
        diagnostics["stealth"] = {
            "requested": True, "applied": applied, "reason": reason,
            "impersonate": target,
        }


def _decode_body(body: bytes, url: str, detect_challenge: bool) -> str:
    text = body.decode("utf-8", errors="replace")
    if detect_challenge:
        head = text[:4096].lstrip().lower()
        if head.startswith(("<!doctype html", "<html")) or "<html" in head:
            from . import challenge
            from .errors import VerificationRequiredError

            verdict = challenge.detect(body)
            # Only a *confident* verdict stops the read. An article that
            # quotes "prove you are not a robot" is still an article.
            if verdict.confident:
                raise VerificationRequiredError(
                    "the site asked for human verification instead of serving the page",
                    hint=("this is a check for a person; it is reported, not bypassed. "
                          "Use another source, or open the page in your own browser"),
                    detail=f"challenge:{verdict.kind}", verdict=verdict, url=url,
                )
    return text


def _resp_header(resp: Any, name: str) -> str:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return ""
    try:
        value = headers.get(name)
    except Exception:
        value = None
    if value:
        return str(value)
    try:
        items = headers.items()
    except Exception:
        return ""
    low = name.lower()
    for key, val in items:
        if str(key).lower() == low:
            return str(val)
    return ""


def _validate_fetch_target(url: str, *, allow_private_hosts: bool) -> str:
    """The `safe_urlopen` policy, applied before a curl request is made.

    URL-text normalization plus a resolution check on every hop. Policy
    failures propagate unchanged (ValueError / SecurityBlockedError) and are
    never converted into a fallback: falling back must not become a way to
    fetch what the standard path refused.
    """
    safe = normalize_public_http_url(url, allow_private_hosts=allow_private_hosts)
    parts = urllib.parse.urlsplit(safe)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    resolve_public_addresses(host, port, allow_private_hosts=allow_private_hosts)
    return safe


def _origin(url: str) -> Tuple[str, str, int]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
    return (scheme, (parts.hostname or "").lower().rstrip("."), port)


def _read_curl_body(resp: Any, max_bytes: int, deadline: float) -> bytes:
    """Read a curl response under the same byte cap and deadline as urllib."""
    chunks: List[bytes] = []
    total = 0
    iterator = None
    if hasattr(resp, "iter_content"):
        try:
            iterator = resp.iter_content(chunk_size=_READ_CHUNK)
        except TypeError:
            iterator = resp.iter_content()
    if iterator is not None:
        for chunk in iterator:
            if not chunk:
                continue
            if time.monotonic() >= deadline:
                raise OperationTimeoutError(
                    "fetch exceeded its total time budget",
                    hint="the server may be trickle-feeding data; retry later",
                    detail="slow_response_deadline",
                )
            total += len(chunk)
            if total > max_bytes:
                raise ExtractionError(
                    f"response exceeded the {max_bytes // (1024 * 1024)} MB cap",
                    detail="response_too_large",
                )
            chunks.append(bytes(chunk))
        return b"".join(chunks)
    body = bytes(getattr(resp, "content", b"") or b"")
    if len(body) > max_bytes:
        raise ExtractionError(
            f"response exceeded the {max_bytes // (1024 * 1024)} MB cap",
            detail="response_too_large",
        )
    return body


def _fetch_with_curl(
    url: str,
    *,
    method: str,
    data: Optional[bytes],
    headers: Dict[str, str],
    timeout: float,
    deadline: float,
    limit: int,
    allow_private_hosts: bool,
    same_origin_redirects: bool,
    diagnostics: Optional[Dict[str, Any]],
) -> Optional[bytes]:
    """Fetch via the browser engine's curl_cffi impersonation session.

    Returns the body bytes, or None when stealth was requested but is not
    available (backend missing, non-https URL) — the caller then uses the
    standard `safe_urlopen` path and the fallback is in `diagnostics`.
    Policy violations raise; they never fall back. Redirects are followed
    manually so every hop passes the same validation as the first URL:
    curl_cffi is told not to redirect on its own. (One honest limitation:
    curl_cffi resolves DNS itself for the connection, so address pinning is
    replaced by validating the resolution immediately before each request
    and, where the installed version accepts it, passing the validated
    addresses as a resolve list.)
    """
    scheme = urllib.parse.urlsplit(url).scheme.lower()
    if scheme != "https":
        _record_stealth(diagnostics, applied=False,
                        reason="stealth transport requires an https URL")
        return None
    safe = _validate_fetch_target(url, allow_private_hosts=allow_private_hosts)
    try:
        from ._internal.browser_engine.transport import _make_curl_session
    except Exception as exc:  # pragma: no cover - import layout guard
        _record_stealth(diagnostics, applied=False,
                        reason=f"stealth helper unavailable ({type(exc).__name__})")
        return None
    major: Optional[int] = None
    import re as _re

    match = _re.search(r"Chrome/(\d+)", headers.get("User-Agent", ""))
    if match:
        major = int(match.group(1))
    try:
        session, error, target = _make_curl_session(major)
    except Exception as exc:
        _record_stealth(diagnostics, applied=False,
                        reason=f"curl_cffi is not installed ({type(exc).__name__})")
        return None
    if session is None:
        _record_stealth(diagnostics, applied=False,
                        reason=str(error or "curl_cffi unavailable"))
        return None
    _record_stealth(diagnostics, applied=True, target=str(target or ""))
    current = safe
    cur_method, cur_data = method, data
    try:
        for hop in range(MAX_REDIRECTS + 1):
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise OperationTimeoutError(
                    "fetch exceeded its total time budget",
                    hint="the server may be trickle-feeding data; retry later",
                    detail="slow_response_deadline",
                )
            parts = urllib.parse.urlsplit(current)
            host = parts.hostname or ""
            port = parts.port or 443
            resolve_entries = [
                f"{host}:{port}:{addr}"
                for addr in resolve_public_addresses(
                    host, port, allow_private_hosts=allow_private_hosts)
            ]
            kwargs: Dict[str, Any] = {
                "headers": headers, "data": cur_data,
                "timeout": min(timeout, remaining_time),
                "allow_redirects": False, "stream": True,
            }
            try:
                params = inspect.signature(session.request).parameters
            except (TypeError, ValueError):  # pragma: no cover - exotic callables
                params = {}
            if "resolve" in params:
                kwargs["resolve"] = resolve_entries
            try:
                resp = session.request(cur_method, current, **kwargs)
            except Exception as exc:
                detail = str(exc)
                if "timed out" in detail.lower() or "timeout" in detail.lower():
                    raise OperationTimeoutError("fetch timed out", detail="timeout") from exc
                raise PageUnavailableError("fetch failed", detail=detail[:300]) from exc
            try:
                status = int(getattr(resp, "status_code", 0) or 0)
                location = _resp_header(resp, "Location")
                if status in (301, 302, 303, 307, 308) and location:
                    if hop >= MAX_REDIRECTS:
                        raise SecurityBlockedError(f"too many redirects (> {MAX_REDIRECTS})")
                    nxt = urllib.parse.urljoin(current, location)
                    nxt_scheme = urllib.parse.urlsplit(nxt).scheme.lower()
                    if current.lower().startswith("https://") and nxt_scheme == "http":
                        raise SecurityBlockedError("redirect downgrades https to http",
                                                   detail=f"code={status}")
                    if same_origin_redirects and _origin(nxt) != _origin(current):
                        raise SecurityBlockedError(
                            "credentialed request redirected to a different origin",
                            detail=f"code={status} cross_origin_redirect")
                    safe_next = _validate_fetch_target(
                        nxt, allow_private_hosts=allow_private_hosts)
                    if status == 303:
                        cur_method, cur_data = "GET", None
                    current = safe_next
                    continue
                if status >= 400:
                    raise _classify_http_error(urllib.error.HTTPError(
                        current, status, str(getattr(resp, "reason", "") or ""),
                        dict(getattr(resp, "headers", {}) or {}), None))
                return _read_curl_body(resp, limit, deadline)
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        raise SecurityBlockedError(f"too many redirects (> {MAX_REDIRECTS})")
    finally:
        close = getattr(session, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass


def fetch_url_text(
    url: str,
    *,
    timeout: float = 30,
    max_bytes: Optional[int] = None,
    deadline_seconds: Optional[float] = None,
    headers: Optional[Dict[str, str]] = None,
    data: Optional[bytes] = None,
    same_origin_redirects: bool = False,
    user_agent: str = DEFAULT_USER_AGENT,
    allow_private_hosts: bool = False,
    detect_challenge: bool = False,
    stealth: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> str:
    """Fetch *url* over SSRF-safe HTTP and return the decoded body text.

    Raises:
      ValueError / SecurityBlockedError  — the URL is not a clean public target
        (propagated from the security layer; never retried or bypassed).
      PageUnavailableError — HTTP status problems, classified by code.
      OperationTimeoutError — the overall deadline expired (slow-drip guard).
      ExtractionError — the response exceeded the size cap.

    `detect_challenge` inspects an HTML response for a human-verification wall
    (CAPTCHA widget, "prove you are not a robot", a Cloudflare/PerimeterX
    interstitial) and raises `VerificationRequiredError` instead of returning
    the wall's markup as if it were content. It never attempts to clear the
    check. Only HTML is inspected: an RSS feed or sitemap that merely mentions
    a block page in an article title must not be mistaken for one.

    `allow_private_hosts` consults IRALENS_ALLOWED_PRIVATE_HOSTS. It is
    only for search transports calling a self-hosted backend; page reads never
    set it, so a private target in page content stays blocked. Credentialed
    provider calls can set `same_origin_redirects` to avoid forwarding secrets.

    `stealth=True` routes through the browser engine's curl_cffi impersonation
    session (the optional `stealth` extra) with the same URL policy, byte cap
    and deadline. When the backend is unavailable the standard transport is
    used unchanged; pass a `diagnostics` dict to record which path served the
    response under `diagnostics["stealth"]`.
    """
    request_headers = {"User-Agent": user_agent, "Accept": "*/*"}
    request_headers.update(headers or {})
    limit = max_bytes or DEFAULT_MAX_BYTES
    remaining = remaining_search_seconds()
    if remaining is not None and remaining <= 0:
        raise budget_exhausted(budget_scope())
    if remaining is not None:
        timeout = min(timeout, remaining)
    transfer = deadline_seconds if deadline_seconds is not None else DEFAULT_DEADLINE_SECONDS
    if remaining is not None:
        transfer = min(transfer, remaining)
    deadline = time.monotonic() + max(0.0, transfer)
    if stealth:
        body = _fetch_with_curl(
            url, method="POST" if data is not None else "GET", data=data,
            headers=request_headers, timeout=timeout, deadline=deadline,
            limit=limit, allow_private_hosts=allow_private_hosts,
            same_origin_redirects=same_origin_redirects, diagnostics=diagnostics)
        if body is not None:
            return _decode_body(body, url, detect_challenge)
    try:
        with safe_urlopen(url, timeout=timeout, headers=request_headers, data=data,
                          allow_private_hosts=allow_private_hosts,
                          same_origin_redirects=same_origin_redirects) as resp:
            body = read_body_with_deadline(resp, limit, deadline)
    except urllib.error.HTTPError as exc:
        raise _classify_http_error(exc) from exc
    except OperationTimeoutError:
        remaining = remaining_search_seconds()
        if remaining is not None and remaining <= 0:
            raise budget_exhausted(budget_scope()) from None
        raise
    except ExtractionError:
        raise
    except Exception as exc:
        # Policy blocks (ValueError / SecurityBlockedError) are not fetch
        # failures — they must surface unchanged so callers never "retry
        # around" the SSRF guard. Timeout-looking URLErrors are transient.
        if isinstance(exc, (ValueError,)):
            raise
        from .errors import SecurityBlockedError

        if isinstance(exc, SecurityBlockedError):
            raise
        detail = str(exc)
        low = detail.lower()
        if "timed out" in low or "timeout" in low:
            remaining = remaining_search_seconds()
            if remaining is not None and remaining <= 0:
                raise budget_exhausted(budget_scope()) from exc
            raise OperationTimeoutError("fetch timed out", detail="timeout") from exc
        raise PageUnavailableError("fetch failed", detail=detail[:300]) from exc
    return _decode_body(body, url, detect_challenge)


def fetch_search_page(
    url: str,
    *,
    timeout: float = 30,
    max_bytes: Optional[int] = None,
    deadline_seconds: Optional[float] = None,
    stealth: Optional[bool] = None,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> str:
    """Fetch the raw HTML/text of a search-engine results page.

    The transport for free engines: no browser engine and no search API key
    involved. Exactly `fetch_url_text` with a browser-like User-Agent and a
    text-friendly Accept header; kept as a named entry point because the
    search stack (and its tests) depend on this being one stable function.

    `stealth` defaults to the `search_stealth_enabled` setting's environment
    form (`IRALENS_SEARCH_STEALTH_ENABLED`): when on and the optional
    curl_cffi backend is installed, the request goes through a Chrome
    impersonation session under the same SSRF policy; otherwise the standard
    transport serves it and `diagnostics` records the fallback.
    """
    return fetch_url_text(
        url,
        timeout=timeout,
        max_bytes=max_bytes,
        deadline_seconds=deadline_seconds if deadline_seconds is not None else timeout,
        headers={"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
        stealth=_stealth_requested(stealth),
        diagnostics=diagnostics,
    )
