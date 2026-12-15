# -*- coding: utf-8 -*-
"""Wayback CDX — open-data dead-link recovery for the read path (R-4).

When a page read fails with `page_unavailable`, the read path may ask the
Wayback Machine for a snapshot and retry against it. The snapshot is always
reported as an archive (`retrieval_method: "archive:wayback"` plus the
capture timestamp) — a dead page answered by its archive is never presented
as the live page.

This module is a read-path helper, not a search backend: it registers in the
provider catalog for `doctor` visibility but does not join search chains.
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional

from ....errors import SourceUnavailableError
from ....fetch import fetch_url_text

AVAILABILITY = "https://archive.org/wayback/available"
CDX = "https://web.archive.org/cdx/search/cdx"


def parse_availability(payload: Any) -> Optional[Dict[str, str]]:
    """Wayback availability API -> {url, timestamp, status} or None."""
    if not isinstance(payload, dict):
        return None
    snapshots = payload.get("archived_snapshots")
    closest = snapshots.get("closest") if isinstance(snapshots, dict) else None
    if not isinstance(closest, dict):
        return None
    url = str(closest.get("url") or "").strip()
    timestamp = str(closest.get("timestamp") or "").strip()
    if not url or not timestamp:
        return None
    return {"url": url, "timestamp": timestamp,
            "status": str(closest.get("status") or "")}


def parse_cdx_rows(text: str) -> list:
    """CDX JSON rows (header first) -> list of {url, timestamp, statuscode}."""
    rows: list[Dict[str, Any]] = []
    try:
        data = json.loads(text)
    except ValueError:
        return rows
    if not isinstance(data, list) or len(data) < 2:
        return rows
    header = data[0]
    if not isinstance(header, list):
        return rows
    for raw in data[1:]:
        if not isinstance(raw, list) or len(raw) != len(header):
            continue
        rows.append({str(k): v for k, v in zip(header, raw, strict=True)})
    return rows


def find_snapshot(url: str, *, timeout: int = 10) -> Optional[Dict[str, str]]:
    """Closest Wayback snapshot for a dead URL; None when the archive has none.

    Raises SourceUnavailableError only when the archive service itself is
    unreachable — "no snapshot" is a clean None, not an error.
    """
    import urllib.parse
    endpoint = AVAILABILITY + "?" + urllib.parse.urlencode({"url": url})
    try:
        text = fetch_url_text(endpoint, timeout=timeout, max_bytes=256 * 1024,
                              headers={"Accept": "application/json",
                                       "User-Agent": "IraLens/0.1"},
                              same_origin_redirects=True)
    except Exception as exc:
        status = getattr(exc, "detail", "") or type(exc).__name__
        raise SourceUnavailableError("wayback availability request failed",
                                     detail=str(status)[:120]) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise SourceUnavailableError("wayback returned an invalid response",
                                     detail="invalid_json_shape") from exc
    return parse_availability(payload)


def cdx_snapshots(url: str, *, limit: int = 5, timeout: int = 10) -> list:
    """Recent surviving captures (status 200, de-duplicated)."""
    import urllib.parse
    params = {"url": url, "output": "json", "limit": str(max(1, limit)),
              "filter": "statuscode:200", "collapse": "digest"}
    endpoint = CDX + "?" + urllib.parse.urlencode(params)
    try:
        text = fetch_url_text(endpoint, timeout=timeout, max_bytes=1024 * 1024,
                              headers={"Accept": "application/json",
                                       "User-Agent": "IraLens/0.1"},
                              same_origin_redirects=True)
    except Exception as exc:
        status = getattr(exc, "detail", "") or type(exc).__name__
        raise SourceUnavailableError("wayback cdx request failed",
                                     detail=str(status)[:120]) from exc
    return parse_cdx_rows(text)
