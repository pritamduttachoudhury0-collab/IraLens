#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Finished-task comparison and browser-free sustained trial (opt-in live)."""

from __future__ import annotations

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from iralens.core import IraLens
from iralens.errors import PageUnavailableError, SourceUnavailableError
from iralens.model import Artifact
from iralens.search.engine import SearchEngine
from iralens.search.engines import build_backends
from iralens.search.schema import EngineOutcome, RankedResult, SearchFilters, SearchOptions, SearchResponse
from iralens.search.urls import domain_of
from iralens.settings import Settings
from iralens.tasks.planner import interpret_task
from iralens.tasks.runner import TaskRunner
from iralens.tasks.schema import TaskOptions, TaskReport

try:
    from reference_api import DEFAULT_PROVIDERS, _extract_results, _request
except ImportError:  # module import from repository root
    from benchmarks.reference_api import DEFAULT_PROVIDERS, _extract_results, _request

CASES = Path(__file__).with_name("task_cases.json")
PAID = ("brave", "tavily", "serper", "google-cse")


def _hit(url: str, title: str, snippet: str = "", engine: str = "fixture") -> RankedResult:
    return RankedResult(title, url, url, snippet, 1.0, {}, [engine], {engine: 1}, None, "unknown", [], [])


def _response(query: str, hits: List[RankedResult], engine: str = "fixture") -> SearchResponse:
    return SearchResponse(query, hits, [], [EngineOutcome(engine, "results" if hits else "empty", "ok", len(hits))],
                          [], {}, {}, [], "none" if hits else "no_results")


def _fixture_search(fault: bool = False) -> Callable[..., Any]:
    def search(query: str, *, engines=(), filters=None, limit=8, timeout_seconds=None, cache=True):
        low = query.casefold()
        if fault and engines and engines[0] == "bing":
            raise SourceUnavailableError("injected upstream failure", detail="fixture_failure")
        if "solar panel" in low:
            return _response(query, [_hit(f"https://vendor{i}.example/", f"Vendor {i} Solar Panel Supplier", "solar panel supplier") for i in range(6)])
        if "1706.03762" in low:
            return _response(query, [_hit("https://arxiv.org/abs/9999.99999", "Wrong paper", "wrong identifier"),
                                     _hit("https://arxiv.org/abs/1706.03762", "Attention Is All You Need", "arXiv:1706.03762")])
        if "guwahati" in low:
            return _response(query, [_hit("https://example.com/shillong", "Shillong Airport", "IATA: SHL"),
                                     _hit("https://www.aai.aero/en/airports/guwahati", "Guwahati Airport", "IATA: GAU")])
        if "cpython" in low or "python/cpython" in low:
            return _response(query, [_hit("https://github.com/python/cpython/releases", "Releases · python/cpython", "official releases")])
        return _response(query, [])
    return search


def _fixture_reader(fault: bool = False) -> Callable[..., Any]:
    def reader(url: str, *, mode="static", max_chars=12000):
        if mode != "static":
            raise AssertionError("browser-free trial attempted a browser")
        if fault and "vendor0" in url:
            raise PageUnavailableError("injected missing page", detail="404")
        if url.startswith("https://vendor"):
            index = url.split("vendor", 1)[1].split(".", 1)[0]
            return Artifact(f"Vendor {index} Solar Panel Supplier", url, "web", content="We manufacture solar panels for industrial customers. We ship to Assam.")
        if url == "https://arxiv.org/abs/1706.03762":
            return Artifact("Attention Is All You Need", url, "web", content="Abstract: We propose a new neural network architecture based solely on attention mechanisms.")
        if url == "https://www.aai.aero/en/airports/guwahati":
            return Artifact("Guwahati Airport", url, "web", content="Guwahati Airport (IATA code: GAU) is located in Assam.")
        if url.startswith("https://github.com/python/cpython"):
            if "/releases" in url:
                return Artifact("Releases · python/cpython", url, "web", content="CPython 3.14.2 was released on 2026-12-01. This is the official release.",
                                metadata={"published_at": "2026-12-01", "date_kind": "publication"})
            return Artifact("python/cpython", url, "web", content="CPython is the Python programming language repository.")
        raise PageUnavailableError("fixture page not found", detail="404")
    return reader


def _fixture_archive(url: str, *, timeout=8.0):
    return None


def _paid_search(provider: str) -> Callable[..., Any]:
    key = os.environ.get(f"IRALENS_BENCHMARK_{provider.upper().replace('-', '_')}_KEY", "") or os.environ.get("SEARCH_API_REFERENCE_KEY", "")
    cx = os.environ.get("SEARCH_API_REFERENCE_CX", "")
    if not key:
        raise ValueError(f"missing key for {provider}: set IRALENS_BENCHMARK_{provider.upper().replace('-', '_')}_KEY")
    if provider == "google-cse" and not cx:
        raise ValueError("google-cse requires SEARCH_API_REFERENCE_CX")
    endpoint = DEFAULT_PROVIDERS[provider]

    def search(query: str, *, engines=(), filters=None, limit=8, timeout_seconds=None, cache=True):
        scoped = query
        for domain in (filters or {}).get("include_domains", []):
            if domain and f"site:{domain}" not in scoped.casefold():
                scoped = f"site:{domain} {scoped}".strip()
        status, payload = _request(provider, endpoint, key, scoped, limit, cx, timeout=float(timeout_seconds or 20))
        if not 200 <= status < 300:
            raise SourceUnavailableError(f"{provider} returned HTTP {status}", detail=f"http_{status}")
        rows = _extract_results(provider, payload)
        hits = [_hit(str(row["url"]), str(row.get("title", "")), str(row.get("snippet", "")), provider) for row in rows if row.get("url")]
        return _response(query, hits, provider)
    return search


def _live_search(timeout: float) -> Callable[..., Any]:
    lens = IraLens()
    settings = Settings(search_mesh_enabled=False, backup_search_provider="", search_timeout_seconds=timeout)
    engine = SearchEngine(settings, backends=build_backends())

    def search(query: str, *, engines=(), filters=None, limit=8, timeout_seconds=None, cache=True):
        return engine.search(query, filters=SearchFilters.build(**(filters or {})), options=SearchOptions(
            max_results=limit, engines=tuple(engines), reformulate=False, timeout_seconds=timeout_seconds,
            cache="use" if cache else "bypass"), context=lens._context)
    return search


def _live_reader() -> Callable[..., Any]:
    lens = IraLens()
    return lambda url, mode="static", max_chars=12000: lens.read(url, mode=mode, max_chars=max_chars, handoff="off")


def _live_archive(url: str, *, timeout=8.0):
    from iralens.search.providers.adapters.wayback import find_snapshot
    return find_snapshot(url, timeout=max(1, int(timeout)))


def _options(case: Dict[str, Any], *, seconds: float, queries: int, reads: int) -> TaskOptions:
    return TaskOptions(context=case.get("context", {}), max_seconds=seconds, per_lookup_seconds=min(8.0, seconds),
                       max_queries=queries, max_reads=reads, browser=False, cache=False)


def _score(case: Dict[str, Any], report: TaskReport) -> Dict[str, Any]:
    failures: List[str] = []
    if report.status != case.get("expected_status", "complete"):
        failures.append(f"status:{report.status}:expected:{case.get('expected_status', 'complete')}")
    if case.get("expected_status") == "complete" and not report.complete:
        failures.append("not_complete")
    if report.progress.get("verified", 0) < int(case.get("min_verified", 0)):
        failures.append("verified_count")
    if case.get("distinct_candidates"):
        verified = [c for c in report.candidates if c.get("status") == "verified"]
        if len({c.get("domain") for c in verified}) < int(case["distinct_candidates"]):
            failures.append("distinct_candidates")
    if case.get("primary") and not any(e.get("source_type") == "primary" for e in report.evidence):
        failures.append("primary_evidence")
    if case.get("passage_required") and not any(e.get("passage") for e in report.evidence):
        failures.append("passage")
    if case.get("exact_identifier") and not any(case["exact_identifier"].casefold() in e.get("url", "").casefold() for e in report.evidence):
        failures.append("exact_identifier")
    if case.get("expected_passage") and not any(case["expected_passage"].casefold() in e.get("passage", "").casefold() for e in report.evidence):
        failures.append("expected_passage")
    if case.get("primary_domains") and not any(domain_of(e.get("url", "")) in case["primary_domains"] and e.get("source_type") == "primary" for e in report.evidence):
        failures.append("primary_domain")
    if case.get("dated") and not any(e.get("published_at") for e in report.evidence):
        failures.append("dated_evidence")
    for domain in case.get("forbidden_evidence_domains", []):
        if any(domain_of(e.get("url", "")) == domain for e in report.evidence):
            failures.append(f"forbidden_evidence:{domain}")
    for role in case.get("required_attempts", []):
        if not any(a.get("role") == role for a in report.attempts):
            failures.append(f"missing_attempt:{role}")
    if report.conflicts and any("no primary" in c.get("explanation", "").casefold() or "no dated" in c.get("explanation", "").casefold() for c in report.conflicts):
        failures.append("unresolved_conflict")
    return {"id": case["id"], "passed": not failures, "completed": report.complete, "failures": failures, "status": report.status,
            "verification_status": report.verification_status, "verified": report.progress.get("verified", 0),
            "elapsed_seconds": report.budget.get("elapsed_seconds", 0), "merged_requests": report.budget.get("merged_requests", 0)}


def _run_case(case: Dict[str, Any], search: Callable[..., Any], reader: Callable[..., Any], archive: Callable[..., Any],
              *, seconds: float, queries: int, reads: int, index: int = 0) -> Dict[str, Any]:
    options = _options(case, seconds=seconds, queries=queries, reads=reads)
    plan = interpret_task(case["request"], options)
    report = TaskReport("task-" + f"{index:032x}", case["request"], plan)
    result = TaskRunner(search, reader, archive=archive).run(report, options)
    return _score(case, result)


def _summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(rows)
    finished = sum(bool(row["completed"]) for row in rows)
    rules_passed = sum(bool(row["passed"]) for row in rows)
    incomplete = [row for row in rows if not row["completed"]]
    rule_failures = [row for row in rows if not row["passed"]]
    return {"tasks": total, "finished": finished, "failed": total - finished,
            "completion_rate": round(finished / total, 6) if total else None,
            "rules_passed": rules_passed, "rule_failures": rule_failures[:20],
            "merged_requests": sum(int(row.get("merged_requests", 0)) for row in rows),
            "failure_counts": {key: sum(row["id"] == key for row in incomplete) for key in sorted({row["id"] for row in incomplete})},
            "failures": incomplete[:20]}


def _compare(cases: List[Dict[str, Any]], providers: List[str], *, seconds: float, queries: int, reads: int,
             synthetic: bool) -> Dict[str, Any]:
    if len(providers) < 2:
        return {"ran": False, "reason": "at least two paid providers are required"}
    if synthetic:
        searchers = {"iralens": _fixture_search(), **{p: _fixture_search() for p in providers}}
        reader, archive = _fixture_reader(), _fixture_archive
    else:
        searchers = {"iralens": _live_search(seconds)}
        reader, archive = _live_reader(), _live_archive
        for provider in providers:
            try:
                searchers[provider] = _paid_search(provider)
            except ValueError as exc:
                return {"ran": False, "reason": str(exc)}
    output = {}
    for name, search in searchers.items():
        rows = [_run_case(case, search, reader, archive, seconds=seconds, queries=queries, reads=reads, index=i)
                for i, case in enumerate(cases)]
        output[name] = _summary(rows)
    return {"ran": True, "mode": "synthetic" if synthetic else "live", "providers": providers,
            "same_downstream_agent": "iralens.tasks.TaskRunner", "same_evidence_rules": True,
            "same_time_budget_seconds": seconds, "browser": False, "results": output}


def _trial(cases: List[Dict[str, Any]], *, tasks: int, duration: int, burst: int, concurrency: int,
           seconds: float, queries: int, reads: int, synthetic: bool, inject: bool) -> Dict[str, Any]:
    search = _fixture_search(fault=inject) if synthetic else _live_search(seconds)
    reader = _fixture_reader(fault=inject) if synthetic else _live_reader()
    archive = _fixture_archive if synthetic else _live_archive
    if not synthetic and inject:
        import threading
        base = search
        base_reader = reader
        counter = 0
        read_counter = 0
        lock = threading.Lock()
        def faulted(query: str, **kwargs):
            nonlocal counter
            with lock:
                counter += 1
                fail = counter % 10 == 1
            if fail:
                raise SourceUnavailableError("controlled upstream fault", detail="benchmark_injection")
            return base(query, **kwargs)
        def faulted_reader(url: str, **kwargs):
            nonlocal read_counter
            with lock:
                read_counter += 1
                fail = read_counter % 17 == 1
            if fail:
                raise PageUnavailableError("controlled missing upstream page", detail="404 benchmark_injection")
            return base_reader(url, **kwargs)
        search, reader = faulted, faulted_reader
    rows: List[Dict[str, Any]] = []
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = []
        for index in range(tasks):
            case = cases[index % len(cases)]
            if duration and index and index % burst == 0:
                target = started + duration * index / tasks
                delay = target - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
            futures.append(pool.submit(_run_case, case, search, reader, archive, seconds=seconds, queries=queries, reads=reads, index=index))
        for future in as_completed(futures):
            rows.append(future.result())
    if duration:
        delay = started + duration - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    return {"ran": True, "mode": "synthetic" if synthetic else "live", "browser": False,
            "duration_seconds": duration, "elapsed_seconds": round(time.monotonic() - started, 4), "burst_size": burst, "concurrency": concurrency,
            "injected_upstream_failures": inject, **_summary(rows)}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="offline synthetic harness; never a replacement measurement")
    parser.add_argument("--compare", action="store_true", help="compare finished tasks against multiple paid providers")
    parser.add_argument("--providers", default="", help="comma-separated: brave,tavily,serper,google-cse")
    parser.add_argument("--trial", action="store_true", help="run a sustained browser-free trial")
    parser.add_argument("--tasks", type=int, default=3000, help="task count (default 3000)")
    parser.add_argument("--tasks-per-day", type=int, default=3000, help="target daily volume; used to validate a launch claim")
    parser.add_argument("--duration", type=int, default=86400, help="trial duration seconds; self-test defaults to 0")
    parser.add_argument("--burst-size", type=int, default=25)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--seconds", type=float, default=15.0, help="same per-task budget for all providers")
    parser.add_argument("--queries", type=int, default=8)
    parser.add_argument("--reads", type=int, default=36)
    parser.add_argument("--inject-failures", action="store_true", help="inject controlled upstream failures to exercise recovery")
    parser.add_argument("--out", default="", help="optional JSON output path")
    args = parser.parse_args(argv)
    if not (args.self_test or args.compare or args.trial):
        parser.error("choose --self-test, --compare, or --trial")
    if args.tasks < 1 or args.burst_size < 1 or args.concurrency < 1 or args.seconds <= 0:
        parser.error("tasks, burst-size, concurrency, and seconds must be positive")
    if args.duration < 0:
        parser.error("duration must be non-negative")
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    synthetic = args.self_test
    providers = [p.strip() for p in args.providers.split(",") if p.strip()]
    if synthetic and not providers:
        providers = ["fixture-a", "fixture-b"]
    if not synthetic and (not providers or len(providers) < 2 or any(p not in PAID for p in providers)) and args.compare:
        parser.error("live comparison requires at least two of brave,tavily,serper,google-cse")
    output: Dict[str, Any] = {"mode": "synthetic" if synthetic else "live", "browser": False,
                              "same_downstream_agent": "iralens.tasks.TaskRunner", "replacement": False, "claim": None}
    if args.compare or synthetic:
        output["comparison"] = _compare(cases, providers, seconds=args.seconds, queries=args.queries, reads=args.reads, synthetic=synthetic)
    if args.trial or synthetic:
        duration = 0 if synthetic and args.duration == 86400 else args.duration
        output["trial"] = _trial(cases, tasks=args.tasks, duration=duration, burst=args.burst_size, concurrency=args.concurrency,
                                  seconds=args.seconds, queries=args.queries, reads=args.reads, synthetic=synthetic,
                                  inject=args.inject_failures or synthetic)
    comparison = output.get("comparison", {})
    trial = output.get("trial", {})
    if (not synthetic and comparison.get("ran") and trial.get("ran") and trial.get("duration_seconds", 0) >= 86400
            and trial.get("elapsed_seconds", 0) >= 86400 and args.tasks_per_day >= 1000 and trial.get("tasks", 0) >= args.tasks_per_day
            and trial.get("failed") == 0 and not trial.get("rule_failures")
            and comparison.get("results", {}).get("iralens", {}).get("failed") == 0
            and not comparison.get("results", {}).get("iralens", {}).get("rule_failures")):
        paid = [comparison["results"].get(p, {}) for p in providers]
        if all(p.get("completion_rate") is not None and p["completion_rate"] <= 1.0 for p in paid):
            output["replacement"] = True
            output["claim"] = "100% on the measured workload."
    text = json.dumps(output, ensure_ascii=False, indent=2)
    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
