#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Project the 3,000-query score: what should it be, and why.

This is a **projection, not a measurement**. It replays the audit's captured
baseline, applies the documented fix semantics of each register entry, and
reports the per-query outcome under two provider conditions. A live run
(`run_audit3000.py --live`) is the only way to *measure* the score; this tool
exists so the number that is being claimed can be traced back to a specific
fix rather than asserted.

    python benchmarks/project_score.py
    python benchmarks/project_score.py --baseline /path/to/iralens.jsonl

Baseline provenance (H-4): the preferred baseline is the audit's own captured
3,000-query run, vendored at `benchmarks/audit3000/baseline/` (drop the
capture in there — see that directory's README — or pass `--baseline`).
If a clone has no vendored capture, the tool regenerates a baseline through
the deterministic OFFLINE pipeline (stub provider) and says so in the banner
and in every derived output. That replay is NOT the audit's live capture and
must never be described as such; the audit's manual evaluations are likewise
reported as `n/a` when they are not vendored.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Set

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from benchmarks.run_audit3000 import (  # noqa: E402
    load_corpus,
    score_record,
)

DEFAULT_BASELINE = REPO / "benchmarks" / "audit3000" / "baseline" / "iralens.jsonl"
DEFAULT_FAILURES = REPO / "benchmarks" / "audit3000" / "baseline" / "failures.jsonl"
DEFAULT_EVALUATIONS = REPO / "benchmarks" / "audit3000" / "baseline" / "evaluations.jsonl"
OUT_DIR = REPO / "benchmarks" / "results" / "project_score"
OFFLINE_BASELINE = OUT_DIR / "baseline-offline.jsonl"

#: How each fix removes each family, and what remains afterwards.
#:
#: `gone`      — the defect cannot recur; the fix removes it at the source.
#: `external`  — what remains is the provider's doing.
#: `unresolved`— what remains is an upstream gap the audit itself could not
#:               attribute, and which the fixed system now *discloses*.
FIX_SEMANTICS: Dict[str, Dict[str, Any]] = {
    "AV": {
        "entries": "E-23, E-21",
        "code": "gone",
        "code_note": "the unconfigured `semantic-search` engine leaves the default "
                     "chain, so 'not installed' is no longer reported as a failure",
        "external": "external",
        "external_note": "a captcha or a provider 429 is the provider's doing; "
                         "E-21 only stops us causing one by bursting",
    },
    "DT": {
        "entries": "E-04",
        "code": "gone",
        "code_note": "a Wikipedia revision timestamp is reported as `modified_at` "
                     "with `date_kind=\"revision\"`; `published_at` stays empty, so "
                     "a revision can never masquerade as a publication date",
        "external": "gone",
        "external_note": "",
    },
    "SN": {
        "entries": "E-03",
        "code": "gone",
        "code_note": "the API is asked for `srprop=snippet|timestamp`; the audit's "
                     "own independent probe confirmed the same query returns a snippet",
        "external": "gone",
        "external_note": "",
    },
    "SITE": {
        "entries": "E-14, E-15",
        "code": "gone",
        "code_note": "the `site:` scope survives tokenizing and reformulation and is "
                     "enforced on the results, so an out-of-scope hit cannot be returned",
        "external": "gone",
        "external_note": "",
    },
    "RL": {
        "entries": "E-22",
        "code": "gone",
        "code_note": "when the coverage verdict is `low` the response now says "
                     "`no_results_reason: \"low_coverage\"` and the summary warns "
                     "that the results are generic filler; research coverage can no "
                     "longer reach success on hits that do not address the question",
        "external": "unresolved",
        "external_note": "the *results* are still weak, and the audit could not "
                         "attribute that upstream (its own S-RL `root_status` is "
                         "\"Unknown\"). The fixed system reports it instead of "
                         "presenting filler as evidence",
    },
}


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            # The audit's two largest JSONL files have no closing fence in
            # the part they start in, so the final row can arrive truncated.
            # A truncated row is not a row.
            continue
    return out


def _regenerate_offline_baseline(n: int) -> List[Dict[str, Any]]:
    """Rebuild a replayable baseline through the deterministic offline pipeline.

    The result is cached at OFFLINE_BASELINE and reused while it still covers
    the corpus. It is a STUB-PROVIDER capture, never the audit's live run.
    """
    if OFFLINE_BASELINE.exists():
        cached = _load_jsonl(OFFLINE_BASELINE)
        if len(cached) == n:
            print(f"reusing cached offline baseline ({len(cached)} rows)")
            return cached
    from benchmarks.run_audit3000 import run_offline_pipeline

    out_dir = OUT_DIR / "audit3000-offline"
    run_offline_pipeline(rows=load_corpus(), out_dir=out_dir)
    src = out_dir / "records-offline.jsonl"
    OFFLINE_BASELINE.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return _load_jsonl(OFFLINE_BASELINE)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=None,
                        help="the audit's captured 3,000-query run (JSONL); "
                             "defaults to benchmarks/audit3000/baseline/iralens.jsonl")
    parser.add_argument("--failures", type=Path, default=None,
                        help="the audit's failure index (JSONL); defaults to "
                             "benchmarks/audit3000/baseline/failures.jsonl")
    parser.add_argument("--evaluations", type=Path, default=None,
                        help="the audit's per-query evaluations (JSONL); defaults to "
                             "benchmarks/audit3000/baseline/evaluations.jsonl")
    args = parser.parse_args()

    corpus = load_corpus()
    n = len(corpus)
    print("=" * 78)
    print("PROJECTION — not a measurement. A live run is the only measurement.")
    print("=" * 78)
    print(f"corpus: {n} queries (sha256 verified)")

    for label, given in (("baseline", args.baseline), ("failures", args.failures),
                         ("evaluations", args.evaluations)):
        if given is not None and not given.exists():
            print(f"{label} not found: {given}", file=sys.stderr)
            return 2

    baseline_path = args.baseline if args.baseline is not None else DEFAULT_BASELINE
    failures_path = args.failures if args.failures is not None else DEFAULT_FAILURES
    evaluations_path = (args.evaluations if args.evaluations is not None
                        else DEFAULT_EVALUATIONS)

    records = _load_jsonl(baseline_path)
    baseline_note = str(baseline_path)
    offline_fallback = False
    if not records:
        # H-4: this clone carries no vendored audit capture. Regenerate a
        # baseline through the deterministic offline pipeline and label it
        # unmissably — the numbers below then describe the pipeline's shape
        # under a stub provider, NOT the audit's live findings.
        print(f"\nno vendored audit baseline at {DEFAULT_BASELINE}")
        print("(drop the audit's capture there — see benchmarks/audit3000/baseline/"
              "README.md — or pass --baseline).")
        print("regenerating a baseline through the deterministic OFFLINE pipeline")
        print("(stub provider) ...")
        records = _regenerate_offline_baseline(n)
        baseline_path = OFFLINE_BASELINE
        offline_fallback = True
        baseline_note = (f"{OFFLINE_BASELINE} — OFFLINE-PIPELINE capture over the stub "
                         "provider, NOT the audit's live capture; the projection below "
                         "describes the pipeline's shape under a stub, not the "
                         "audit's findings")
    failures = _load_jsonl(failures_path)
    evaluations = _load_jsonl(evaluations_path)

    # ---- 1. the audit's own failure index -------------------------------
    index: Dict[str, Set[str]] = defaultdict(set)
    local_fixtures: List[Dict[str, Any]] = []
    for f in failures:
        qid = f.get("query_id")
        if qid is None:
            # A few of the audit's failure records are controlled offline
            # fixtures (a classifier probe, a two-writer session probe). They
            # are not attached to a query, so they are reported separately
            # rather than counted as a 3,001st query.
            local_fixtures.append(f)
            continue
        index[str(qid)].add(str(f.get("issue_id")))
    confirmed_defective: Set[str] = set()
    unresolved_relevance: Set[str] = set()
    for e in evaluations:
        judgment = (e.get("dimensions") or {}).get("relevance", {}).get("judgment")
        if judgment == "defective_unrelated_or_generic_filler":
            confirmed_defective.add(str(e.get("query_id")))
        elif judgment == "unresolved":
            unresolved_relevance.add(str(e.get("query_id")))

    print(f"\nbaseline in use: {baseline_note}")
    print(f"failure index:   {failures_path if failures else 'not vendored with this clone'}")
    print(f"evaluations:     {evaluations_path if evaluations else 'not vendored with this clone'}")

    print("\n1. THE AUDIT'S OWN FAILURE INDEX (as captured)")
    print("-" * 78)
    if index:
        fam_queries: Counter = Counter()
        for _qid, fams in index.items():
            for fam in fams:
                fam_queries[fam] += 1
        for fam, count in fam_queries.most_common():
            print(f"   {fam:<10} {count:>5} queries")
        with_fail = sum(1 for fams in index.values() if fams)
        print(f"   {'TOTAL':<10} {with_fail:>5} of {n} queries carry at least one failure")
        if local_fixtures:
            print(f"   plus {len(local_fixtures)} controlled offline fixtures "
                  f"(not query-scoped): "
                  f"{', '.join(sorted(str(f.get('failure_id')) for f in local_fixtures))}")
    else:
        print("   (failure index not available)")

    # ---- 2. score the baseline with the current predicates --------------
    from iralens.search.coverage import assess_coverage

    per_query: List[Dict[str, Any]] = []
    for rec in records:
        findings, checked = score_record(rec)
        code = Counter(f.family for f in findings if f.cause == "code")
        external = Counter(f.family for f in findings if f.cause == "external")
        unresolved = Counter(f.family for f in findings if f.cause == "unresolved")
        response = rec.get("response") or {}
        results = response.get("results") or []
        query = rec.get("query") or response.get("query") or ""
        low = bool(results) and assess_coverage(query, results).get("status") == "low"
        per_query.append({
            "query_id": rec.get("query_id"),
            "code": code, "external": external, "unresolved": unresolved,
            "checked": checked,
            "results": len(results),
            "low_coverage": low,
        })

    print("\n2. THE SAME BASELINE, SCORED WITH TODAY'S PREDICATES")
    print("-" * 78)
    tot_code = sum(sum(r["code"].values()) for r in per_query)
    tot_ext = sum(sum(r["external"].values()) for r in per_query)
    tot_unr = sum(sum(r["unresolved"].values()) for r in per_query)
    tot_checks = sum(sum(r["checked"].values()) for r in per_query)
    print(f"   checks            {tot_checks}")
    print(f"   code-caused       {tot_code}")
    print(f"   external          {tot_ext}")
    print(f"   unresolved        {tot_unr}")
    print(f"   queries with >=1 code-caused failure: "
          f"{sum(1 for r in per_query if r['code'])}")

    # ---- 3. apply the fix semantics -------------------------------------
    print("\n3. FIX SEMANTICS — what each register entry removes")
    print("-" * 78)
    for fam, spec in FIX_SEMANTICS.items():
        print(f"   {fam:<6} {spec['entries']:<12} code -> {spec['code']:<10} "
              f"external -> {spec['external']}")

    def project(providers_healthy: bool) -> Dict[str, int]:
        """Per-query outcome after the fixes.

        For each family the fix semantics above decide what survives:
        DT, SN, SITE and the code half of AV are removed at the source; the
        code half of RL is removed because the response now discloses low
        coverage; the provider half of AV survives only if the provider is
        degraded.
        """
        out = Counter()
        for r in per_query:
            code = set(r["code"])
            external = set(r["external"])
            unresolved = set(r["unresolved"])

            code -= {"DT", "SN", "SITE", "AV", "RL"}
            external -= {"DT", "SN", "SITE", "RL"}
            if providers_healthy:
                external -= {"AV"}
            if r["low_coverage"]:
                # After E-22 the response discloses the gap, so this stops
                # being "we hid it" and becomes "the results are weak" — an
                # upstream gap the audit could not attribute.
                unresolved.add("RLR")

            out["queries"] += 1
            if code:
                out["code_fail"] += 1
            elif external:
                out["external_fail"] += 1
            elif unresolved:
                out["unresolved_only"] += 1
            else:
                out["clean"] += 1
        return dict(out)

    healthy = project(True)
    degraded = project(False)

    print("\n4. PROJECTED PER-QUERY OUTCOME")
    print("-" * 78)
    for label, proj in (("providers healthy", healthy), ("providers degraded", degraded)):
        print(f"   {label:<20} clean {proj.get('clean', 0):>5}/{n}   "
              f"code-fail {proj.get('code_fail', 0):>5}   "
              f"external-fail {proj.get('external_fail', 0):>5}   "
              f"unresolved-only {proj.get('unresolved_only', 0):>5}")

    # ---- 5. the three headline numbers ----------------------------------
    print("\n5. THE THREE HEADLINE NUMBERS (out of 3,000)")
    print("-" * 78)
    a = healthy.get("code_fail", 0)
    b = confirmed_defective
    print(f"   (a) no CODE-caused failure   {n - a:>5}/{n}  = {(n - a) / n * 100:5.1f}%")
    print("       what the project controls; the number that should be 100%")
    if b:
        print(f"   (b) no defect at all         {n - len(b):>5}/{n}  = "
              f"{(n - len(b)) / n * 100:5.1f}%")
        print(f"       using the audit's own MANUALLY CONFIRMED relevance defects "
              f"({len(b)} of {n})")
    else:
        print("   (b) no defect at all             n/a — the audit's manual evaluations")
        print("       (evaluations.jsonl) are not vendored with this clone. The audit's")
        print("       own count was 2,955/3,000 (45 confirmed relevance defects); it is")
        print("       reported from the audit's register, not recomputed here.")
    print(f"   (c) no finding at all        {healthy.get('clean', 0):>5}/{n}  = "
          f"{healthy.get('clean', 0) / n * 100:5.1f}%")
    print(f"       strictest reading: the coverage proxy still objects to "
          f"{healthy.get('unresolved_only', 0)} queries")
    print()
    if b:
        print("   Which of these answers 'how many queries return real results'?")
        print("   (b). It is the audit's own count: every query except the 45 whose")
        print("   results a human read and judged to be unrelated or generic filler.")
        print("   (a) is what this project controls; (c) is the strictest reading of")
        print("   the audit's index, in which an unresolved upstream finding is not")
        print("   a pass either.")
        print()
    if offline_fallback:
        print("   NOTE: this run replays a STUB-PROVIDER baseline. The audit's own")
        print("   coverage caveat (results recorded while a provider was captcha'd)")
        print("   does not apply here; these numbers describe the pipeline's shape")
        print("   under a stub only.")
        print()
    else:
        print("   ONE CAVEAT on (c), stated rather than buried: the coverage verdict")
        print("   is computed on the baseline's CAPTURED results, and those were")
        print("   recorded while DuckDuckGo was behind a captcha, so the loose")
        print("   engine (Bing) was the only one standing. Live, the captcha'd")
        print("   engine returns 10 of 10 on-target results for the full question")
        print("   where the loose one returns 0 of 10 (benchmarks/ab_query_forms.py).")
        print(f"   The {healthy.get('unresolved_only', 0)} unresolved queries would")
        print("   therefore mostly clear with a healthy provider -- but four")
        print("   questions are not enough to put a number on that, so no number is")
        print("   put on it. The projection does not claim it.")

    # ---- 6. proxy calibration -------------------------------------------
    if confirmed_defective:
        flagged = {r["query_id"] for r in per_query if r["low_coverage"]}
        tp = len(flagged & confirmed_defective)
        fp = len(flagged - confirmed_defective)
        fn = len(confirmed_defective - flagged)
        print("\n6. CALIBRATION — the coverage proxy vs the audit's manual review")
        print("-" * 78)
        print(f"   proxy flags {len(flagged):>5} queries; the audit confirmed "
              f"{len(confirmed_defective):>4} by hand")
        print(f"   precision {tp / max(tp + fp, 1):.3f}   recall {tp / max(tp + fn, 1):.3f}")
        print(f"   {len(unresolved_relevance)} of the {n} queries were never "
              f"manually reviewed at all")
        print("   => the proxy is a blunt instrument. It is reported as "
              "'unresolved', never as a pass and never as a code failure.")

    # ---- 7. write the machine-readable result ---------------------------
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "note": "PROJECTION, not a measurement. Only a live run measures the score.",
        "queries": n,
        "audit_failure_index": {
            "queries_with_any_failure": sum(1 for f in index.values() if f),
            "by_family": dict(Counter(
                fam for fams in index.values() for fam in fams)),
        },
        "baseline_scored": {
            "checks": tot_checks, "code": tot_code, "external": tot_ext,
            "unresolved": tot_unr,
        },
        "projected": {
            "providers_healthy": healthy,
            "providers_degraded": degraded,
        },
        "headline": {
            "no_code_caused_failure": f"{n - a}/{n}",
            "no_defect_at_all_audit_manual": (
                f"{n - len(b)}/{n}" if b
                else "n/a — evaluations.jsonl not vendored with this clone; "
                     "the audit's register reports 2955/3000"),
            "no_finding_at_all_strict": f"{healthy.get('clean', 0)}/{n}",
        },
        "baseline_source": baseline_note,
        "offline_stub_baseline": offline_fallback,
        "audit_evaluations_vendored": bool(evaluations),
        "fix_semantics": FIX_SEMANTICS,
    }
    out = OUT_DIR / "projection.json"
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nwritten: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
