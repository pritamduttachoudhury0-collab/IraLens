#!/usr/bin/env python3
"""Summarize the per-query failure ledger in a benchmark results.json.

The oracle is bounded by the candidate pool recorded in that benchmark run.
A query labeled ``retrieval_or_gold_predicate_mismatch`` is not asserted to be
an upstream retrieval failure: it can also mean the frozen gold predicate is
too narrow or the candidate pool was too shallow.

Usage:
    python benchmarks/analyze_failures.py benchmarks/results/results.json
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List


def summarize(payload: Dict[str, Any]) -> Dict[str, Any]:
    queries = (payload.get("search") or {}).get("queries") or []
    counts = Counter(str(row.get("failure_stage", "unclassified")) for row in queries)
    oracle_hits = sum(bool(row.get("oracle_candidate_hit")) for row in queries)
    ranking_rescues = sum(bool(row.get("ranking_rescue")) for row in queries)
    failures = [row for row in queries if not row.get("quality_hit")]
    return {
        "query_count": len(queries),
        "oracle_candidate_hits": oracle_hits,
        "oracle_candidate_rate": oracle_hits / len(queries) if queries else None,
        "ranking_rescues": ranking_rescues,
        "ranking_rescue_rate": ranking_rescues / len(queries) if queries else None,
        "failure_stages": dict(sorted(counts.items())),
        "failures": failures,
    }


def _provider_statuses(row: Dict[str, Any]) -> str:
    outcomes = row.get("outcomes") or []
    return ", ".join(
        f"{item.get('engine', '?')}:{item.get('status', '?')}/{item.get('kind', '?')}"
        for item in outcomes
    ) or "no provider outcomes"


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="run_benchmark.py results.json")
    args = parser.parse_args(argv)
    try:
        payload = json.loads(args.results.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(f"cannot read results file: {exc}")
    report = summarize(payload)
    print(f"queries: {report['query_count']}")
    print(f"oracle candidate hits: {report['oracle_candidate_hits']} "
          f"({report['oracle_candidate_rate']!r})")
    print(f"ranking rescues beyond top 5: {report['ranking_rescues']} "
          f"({report['ranking_rescue_rate']!r})")
    print("failure stages:")
    for stage, count in report["failure_stages"].items():
        print(f"  {stage}: {count}")
    print("\nfailed queries:")
    for row in report["failures"]:
        print(f"  {row.get('id', '?')} [{row.get('category', '?')}] "
              f"stage={row.get('failure_stage', 'unclassified')} "
              f"oracle_rank={row.get('oracle_rank')!r} "
              f"query={row.get('query', '')!r}")
        print(f"    providers: {_provider_statuses(row)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
