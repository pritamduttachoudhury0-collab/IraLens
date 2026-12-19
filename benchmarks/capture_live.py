#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Capture LIVE provider fixtures for the mesh — the networked half of M1.

Run this where the network is open (CI nightly, an operator's laptop):

    python benchmarks/capture_live.py
    python benchmarks/capture_live.py --lanes brave,common-crawl --out DIR

For each lane it performs one real request through that lane's adapter and
records the RAW response next to the sanitized request metadata:

    <out>/<lane>/<utc-timestamp>.json
    <out>/capture-manifest.json        (sha256 of every capture)

These files are the "recorded fixtures" the offline contract tests pin
against. A provider refusal is CAPTURED AS A REFUSAL (ok=false, typed
reason) — never a fake success and never a failed run; the mesh's honesty
rules apply to the capture tool too. Secrets never reach disk: API keys are
redacted from URLs, headers and bodies before writing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from iralens.search.providers.adapters import build_mesh_backends  # noqa: E402
from iralens.search.schema import SearchFilters  # noqa: E402

DEFAULT_LANES = ("bing", "mwmbl", "brave-web", "marginalia", "duckduckgo",
                 "mojeek", "google-web", "common-crawl", "brave", "tavily", "google-pse")
PROBE_QUERIES = ("solar cell efficiency",)
PROBE_SITE_QUERIES = ("site:example.com test",)
_SECRET = re.compile(r"(?i)(key|token|secret|password|authorization)=([^&\"'\s]+)")
_REDACT = r"\1=***"


def sanitize(text: str) -> str:
    return _SECRET.sub(_REDACT, text)


def sanitize_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name, value in (headers or {}).items():
        out[name] = "***" if any(m in name.lower() for m in
                                 ("token", "key", "authorization", "secret")) else value
    return out


def _capture_lane(lane: str, backend: Any, query: str, filters: SearchFilters,
                  context: Any) -> Dict[str, Any]:
    """One real request through the lane's own adapter; record raw or refusal."""
    module = sys.modules.get(type(backend).__module__)
    # HTML lanes import `fetch_serp_html`, while API lanes import
    # `fetch_url_text`. Intercept the function actually called by the adapter;
    # patching only the latter previously lost Bing/DDG's raw HTML entirely.
    transport = next((name for name in ("fetch_url_text", "fetch_serp_html")
                      if module is not None and callable(getattr(module, name, None))), "")
    original = getattr(module, transport) if transport else None
    recorded: Dict[str, Any] = {}

    def recording_fetch(*args, **kwargs):
        # HTML helper signature is (context, url, timeout); API transport is
        # (url, ...). Keep the exact call shape so tests and real lanes agree.
        url = args[1] if transport == "fetch_serp_html" else args[0]
        recorded["request"] = {
            "url": sanitize(url),
            "headers": sanitize_headers(kwargs.get("headers")),
            "body": sanitize((kwargs.get("data") or b"").decode("utf-8", "replace")),
        }
        if len(args) >= 3 and transport == "fetch_serp_html":
            recorded["request"]["timeout"] = args[2]
        elif "timeout" in kwargs:
            recorded["request"]["timeout"] = kwargs["timeout"]
        text = original(*args, **kwargs)
        recorded["response"] = text
        return text

    if original is not None and module is not None:
        setattr(module, transport, recording_fetch)
    try:
        hits = backend.search(backend.build_query(query, filters), filters, 5, context)
        return {"lane": lane, "query": query, "ok": True,
                "request": recorded.get("request", {}),
                "response": sanitize(recorded.get("response", ""))[:200_000],
                "hits": [{"title": h.title, "url": h.url} for h in hits[:5]]}
    except Exception as exc:
        return {"lane": lane, "query": query, "ok": False,
                "request": recorded.get("request", {}),
                "response": sanitize(recorded.get("response", ""))[:200_000],
                "reason": getattr(exc, "error_type", type(exc).__name__),
                "detail": sanitize(str(getattr(exc, "detail", "")))[:200]}
    finally:
        if original is not None and module is not None:
            setattr(module, transport, original)


def write_capture(out_dir: Path, payload: Dict[str, Any]) -> Path:
    lane_dir = out_dir / str(payload.get("lane", "unknown"))
    lane_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = lane_dir / f"{stamp}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    return path


def write_manifest(out_dir: Path, entries: List[Dict[str, Any]]) -> Path:
    manifest = out_dir / "capture-manifest.json"
    existing: List[Dict[str, Any]] = []
    if manifest.is_file():
        try:
            loaded = json.loads(manifest.read_text(encoding="utf-8"))
            existing = loaded.get("captures", []) if isinstance(loaded, dict) else []
        except ValueError:
            existing = []
    payload = {"captures": existing + entries}
    manifest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    return manifest


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path,
                        default=REPO / "benchmarks" / "fixtures" / "captured")
    parser.add_argument("--lanes", default=",".join(DEFAULT_LANES),
                        help="comma-separated lane ids")
    parser.add_argument("--strict", action="store_true",
                        help="exit non-zero when any lane refuses (CI capture)")
    args = parser.parse_args(argv)

    backends = build_mesh_backends()
    # existing keyless HTML lanes live in the engines registry
    from iralens.search.engines import build_backends
    all_backends = build_backends()
    lanes = [name.strip() for name in args.lanes.split(",") if name.strip()]

    context = types.SimpleNamespace(config=None)
    entries: List[Dict[str, Any]] = []
    failures: List[str] = []
    for lane in lanes:
        backend = all_backends.get(lane) or backends.get(lane)
        if backend is None:
            print(f"  {lane}: unknown lane (skipped)")
            continue
        query = PROBE_SITE_QUERIES[0] if lane == "common-crawl" else PROBE_QUERIES[0]
        filters = SearchFilters.build(include_domains=("example.com",)) \
            if lane == "common-crawl" else SearchFilters.build()
        payload = _capture_lane(lane, backend, query, filters, context)
        payload["captured_at"] = datetime.now(timezone.utc).isoformat()
        path = write_capture(args.out, payload)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        entries.append({"file": str(path.relative_to(args.out)), "lane": lane,
                        "sha256": digest, "ok": payload["ok"],
                        "captured_at": payload["captured_at"]})
        status = "captured" if payload["ok"] else f"refused ({payload.get('reason')})"
        print(f"  {lane}: {status}")
        if not payload["ok"]:
            failures.append(lane)

    manifest = write_manifest(args.out, entries)
    print(f"\nmanifest: {manifest} ({len(entries)} captures)")
    if failures and args.strict:
        print(f"strict: lanes refused: {', '.join(failures)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
