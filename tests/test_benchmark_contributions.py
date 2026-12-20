"""Benchmark accounting must reflect actual provider observations."""
from __future__ import annotations

from benchmarks import analyze_failures, run_benchmark as bench


class System(bench.System):
    def search(self, query, engines=()):
        name = engines[0]
        if query == "shared":
            urls = {"bing": "https://good.test/shared", "mwmbl": "https://good.test/shared"}
        elif query == "only-bing":
            urls = {"bing": "https://good.test/only"}
        elif query == "only-mwmbl":
            urls = {"mwmbl": "https://good.test/only"}
        else:
            urls = {}
        url = urls.get(name)
        return bench.SearchObservation(query=query, results=([{"url": url, "title": "Good", "snippet": ""}]
                                                             if url else []), outcomes=[])


def entry(query):
    return {"id": query, "query": query, "category": "factual", "split": "dev",
            "acceptable_domains": ["good.test"], "expected_phrases": []}


def test_solo_saver_is_computed_per_query_not_initialized_to_zero():
    report = bench.run_redundancy_phase(System(), [entry(q) for q in ("shared", "only-bing", "only-mwmbl", "none")],
                                        engines=("bing", "mwmbl"), log=lambda _: None)
    assert report["solo_saver"] == {"bing": 1, "mwmbl": 1}
    assert report["solo_quality_saver"] == {"bing": 1, "mwmbl": 1}
    assert report["engines"]["bing"]["successes"] == 2
    assert report["engines"]["mwmbl"]["quality_successes"] == 2


def test_redundancy_counts_distinct_known_index_families_not_transports():
    rates = {"bing": 0.9, "duckduckgo": 0.9, "searxng": 0.9, "brave": 0.9, "brave-web": 0.9, "mwmbl": 0.9}
    redundancy = {"engines": {n: {"success_rate": v} for n, v in rates.items()}, "solo_saver": {}, "sample_size": 10}
    metrics = bench.compute_metrics(search={"queries": []}, extraction={"urls": []}, redundancy=redundancy,
                                    honesty={"checks": []}, load=None, tests=None, reference=None,
                                    thresholds=bench.load_json(bench.THRESHOLDS_PATH))
    assert metrics["general_engines_at_threshold"] == sorted(rates)
    assert metrics["independent_index_families_at_threshold"] == ["bing", "brave", "mwmbl"]
    assert set(metrics["independent_engines_at_threshold"]) == {"bing", "brave", "mwmbl"}


def test_oracle_candidate_diagnostics_separate_retrieval_from_ranking():
    candidates = [
        {"url": f"https://noise{i}.test/page", "title": "Unrelated", "engines": ["bing"]}
        for i in range(5)
    ]
    candidates.append({"url": "https://good.test/result", "title": "Gold answer",
                       "engines": ["mwmbl"]})
    scored = bench.score_query(entry("oracle"), bench.SearchObservation(
        query="oracle", results=candidates, outcomes=[]))
    assert not scored["quality_hit"]
    assert scored["oracle_candidate_hit"]
    assert scored["oracle_rank"] == 6
    assert scored["ranking_rescue"]
    assert scored["failure_stage"] == "ranking"
    assert scored["candidate_judgments"][-1] == {
        "rank": 6, "host": "good.test", "matched_by": "domain:good.test",
        "engines": ["mwmbl"],
    }


def test_failure_ledger_summary_counts_oracle_and_ranking_rescues():
    report = analyze_failures.summarize({"search": {"queries": [
        {"id": "a", "quality_hit": True, "oracle_candidate_hit": True,
         "ranking_rescue": False, "failure_stage": "passed"},
        {"id": "b", "quality_hit": False, "oracle_candidate_hit": True,
         "ranking_rescue": True, "failure_stage": "ranking"},
        {"id": "c", "quality_hit": False, "oracle_candidate_hit": False,
         "ranking_rescue": False, "failure_stage": "provider_empty"},
    ]}})
    assert report["query_count"] == 3
    assert report["oracle_candidate_hits"] == 2
    assert report["ranking_rescues"] == 1
    assert report["failure_stages"] == {"passed": 1, "provider_empty": 1, "ranking": 1}
    assert [row["id"] for row in report["failures"]] == ["b", "c"]


def test_benchmark_aggregates_actual_contributions_and_keyed_attempts():
    records = [{"provider_contributions": {"bing": {"index_family": "bing", "attempted_queries": 1,
        "attempts": 2, "raw_hits": 3, "returned_results": 1, "exclusive_results": 1, "latency_seconds": 0.5}}},
        {"provider_contributions": {"bing": {"index_family": "bing", "attempted_queries": 1,
        "attempts": 1, "raw_hits": 2, "returned_results": 1, "shared_results": 1, "latency_seconds": 0.25}}}]
    totals = bench.aggregate_provider_contributions(records)
    assert totals["bing"]["attempts"] == 3 and totals["bing"]["raw_hits"] == 5
    assert totals["bing"]["returned_results"] == 2 and totals["bing"]["exclusive_results"] == 1
    assert totals["bing"]["shared_results"] == 1 and totals["bing"]["latency_seconds"] == 0.75
    observation = bench.SearchObservation(query="q", results=[{"url": "https://good.test/a", "title": "Good"}],
                                           outcomes=[{"engine": "brave", "status": "results"}])
    score = bench.score_query(entry("q"), observation)
    assert score["quality_hit"] and score["keyed_attempted"] and not score["free_quality_hit"]
    observation.outcomes = [{"engine": "paid-backup", "status": "skipped", "attempts": 1,
                             "kind": "budget_exhausted", "budget_scope": "provider"}]
    observation.budget = {"exhausted": False, "provider_slices_exhausted": ["paid-backup"]}
    score = bench.score_query(entry("q"), observation)
    assert score["paid_attempted"] and score["keyed_attempted"] and not score["free_quality_hit"]
    assert score["budget"]["provider_slices_exhausted"] == ["paid-backup"]
    observation.outcomes[0]["attempts"] = 0
    score = bench.score_query(entry("q"), observation)
    assert not score["paid_attempted"] and not score["keyed_attempted"] and score["free_quality_hit"]
