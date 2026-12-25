#!/usr/bin/env python3
"""Run up to two live, uncached long-form search probes and save evidence.

This is a diagnostic, not a scored benchmark: it reports the real results and
provider outcomes for the supplied questions without changing frozen corpora.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence


def _search(lens: Any, query: str) -> dict[str, Any]:
    started = time.monotonic()
    record: dict[str, Any] = {"query": query}
    try:
        response = lens.search_api(
            query,
            options={"max_results": 5, "reformulate": True, "cache": "bypass"},
        )
        payload = response.to_dict()
        record.update({
            "no_results_reason": payload.get("no_results_reason"),
            "coverage": payload.get("coverage"),
            "degraded": payload.get("degraded"),
            "budget": payload.get("budget"),
            "results": [
                {"title": item.get("title", ""), "url": item.get("url", ""),
                 "snippet": item.get("snippet", ""), "engines": item.get("engines", []),
                 "score": item.get("score")}
                for item in payload.get("results", [])[:5]
            ],
            "providers": [
                {key: outcome.get(key) for key in
                 ("engine", "status", "kind", "count", "attempts", "latency_seconds", "detail")}
                for outcome in payload.get("outcomes", [])
            ],
            "provider_contributions": payload.get("provider_contributions", {}),
            "query_forms": payload.get("queries", []),
        })
    except Exception as exc:  # keep evidence for both probes even if one fails
        record["error"] = {
            "type": getattr(exc, "error_type", type(exc).__name__),
            "detail": str(getattr(exc, "detail", "") or exc)[:300],
        }
    record["latency_seconds"] = round(time.monotonic() - started, 3)
    return record


def _command_escape(value: str) -> str:
    """Escape workflow-command data so query/result text cannot forge commands."""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _step_summary(report: dict[str, Any]) -> str:
    """A readable, HTML-escaped summary visible in the GitHub check API."""
    lines = ["# Long-form IraLens search probe", "",
             "Live uncached diagnostic; not a benchmark score.", ""]
    for index, record in enumerate(report.get("queries", []), 1):
        payload = html.escape(json.dumps(record, indent=2, ensure_ascii=False))
        lines.extend((f"## Query {index}", "", "<pre>", payload, "</pre>", ""))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", action="append", required=True,
                        help="question to search (repeat at most twice)")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if not 1 <= len(args.query) <= 2:
        parser.error("supply one or two --query values")

    os.environ["IRALENS_CACHE_ENABLED"] = "false"
    from iralens import IraLens

    started = datetime.now(timezone.utc).isoformat()
    records: list[dict[str, Any]] = []
    with IraLens() as lens:
        for query in args.query:
            records.append(_search(lens, query))
    report = {
        "schema": "iralens-long-form-probe/1",
        "generated_at": started,
        "mode": "live uncached diagnostic; not a benchmark score",
        "queries": records,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary_file:
            summary_file.write(_step_summary(report))
    for index, record in enumerate(records, 1):
        print(f"\n[{index}] {record['query']}")
        print(f"latency={record['latency_seconds']}s results={len(record.get('results', []))} "
              f"reason={record.get('no_results_reason') or '-'}")
        for result in record.get("results", []):
            print(f"  {result['title']} — {result['url']}")
        for provider in record.get("providers", []):
            print(f"  provider {provider.get('engine')}: {provider.get('status')} "
                  f"{provider.get('kind') or ''}")
        annotation = {
            "query": record["query"],
            "latency_seconds": record["latency_seconds"],
            "no_results_reason": record.get("no_results_reason"),
            "coverage": record.get("coverage"),
            "query_forms": record.get("query_forms", []),
            "results": record.get("results", []),
            "providers": record.get("providers", []),
            "error": record.get("error"),
        }
        print("::notice title=Long-form search probe::" + _command_escape(
            json.dumps(annotation, ensure_ascii=False, separators=(",", ":"))))
        if record.get("error"):
            print(f"  error {record['error']['type']}: {record['error']['detail']}")
    print(f"\nEvidence: {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
