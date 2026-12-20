"""Query operators compile once and retain honest verification evidence."""
from __future__ import annotations

import pytest

from iralens.search.queryplan import compile_query, violates_exclusions
from iralens.search.reformulate import reformulate
from iralens.search.querytext import quoted_phrases
from iralens.search.schema import FilterError, SearchFilters


def test_compiles_supported_operators_and_keeps_exact_and_negative_terms():
    plan = compile_query(
        'site:docs.python.org/3 filetype:pdf after:2023-01-01 '
        'before:2024-01-01 "async task groups" -legacy'
    )

    assert plan.provider_query == '"async task groups" -legacy'
    assert plan.ranking_query == '"async task groups"'
    assert plan.site_scopes == ("docs.python.org/3",)
    assert plan.exact_phrases == ("async task groups",)
    assert plan.excluded_terms == ("legacy",)
    assert plan.filters.include_domains == ("docs.python.org",)
    assert plan.filters.file_type == "pdf"
    assert plan.filters.date_from == "2023-01-01"
    assert plan.filters.date_to == "2024-01-01"
    assert set(plan.compiled_operators) == {
        "site", "filetype", "after", "before", "exact_phrase", "exclude_terms",
    }


def test_operators_inside_quoted_phrases_are_not_compiled():
    plan = compile_query('"after:2020-01-01 filetype:pdf" Python')
    assert plan.filters.date_from is None
    assert plan.filters.file_type is None
    assert plan.provider_query == '"after:2020-01-01 filetype:pdf" Python'
    assert plan.exact_phrases == ("after:2020-01-01 filetype:pdf",)


def test_conflicting_or_invalid_structured_constraints_fail_closed():
    with pytest.raises(FilterError, match="conflicts"):
        compile_query("filetype:pdf report", SearchFilters.build(file_type="docx"))
    with pytest.raises(FilterError, match="invalid after"):
        compile_query("after:2023-02-30 report")
    with pytest.raises(FilterError, match="date_from must not be after"):
        compile_query("after:2024-01-01 before:2023-01-01 report")


def test_constraint_verification_is_three_state_and_exclusions_are_conservative():
    plan = compile_query('site:docs.python.org/3 filetype:pdf "task groups" -legacy')
    candidate = {
        "url": "https://docs.python.org/3/library/asyncio-task.html.pdf",
        "title": "Task groups",
        "snippet": "A guide to task groups.",
        "published_at": None,
    }
    report = plan.verify_result(candidate)
    assert report["constraints"]["site"]["status"] == "PASS"
    assert report["constraints"]["file_type"]["status"] == "PASS"
    assert report["constraints"]["phrase:task groups"]["status"] == "PASS"
    assert report["constraints"]["exclude:legacy"]["status"] == "UNKNOWN"
    assert report["status"] == "UNKNOWN"
    assert not violates_exclusions(candidate, plan)

    candidate["snippet"] = "Legacy task groups are deprecated."
    assert violates_exclusions(candidate, plan)
    assert plan.verify_result(candidate)["constraints"]["exclude:legacy"]["status"] == "FAIL"


def test_negative_phrases_survive_reformulation_and_filter_visible_violations():
    plan = compile_query('paper search -legacy -"systematic review"')
    assert plan.excluded_terms == ("legacy", "systematic review")
    assert plan.preserve_exclusions("paper search reformulated legacy") == (
        'paper search reformulated -legacy -"systematic review"')
    assert violates_exclusions(
        {"title": "A systematic review", "snippet": "A paper"}, plan)
    assert not violates_exclusions(
        {"title": "A useful paper", "snippet": "Search methods"}, plan)


def test_path_scope_checks_segment_boundaries():
    plan = compile_query("site:example.org/docs search")
    assert plan.verify_result({"url": "https://example.org/docs/api"})["status"] == "PASS"
    assert plan.verify_result({"url": "https://example.org/docs-old/api"})["status"] == "FAIL"
    assert plan.verify_result({"url": "https://example.org.attacker.invalid/docs"})["status"] == "FAIL"


def test_all_reformulation_strategies_retain_original_exact_phrases():
    query = '"cheap car" cheap repair and "annual report" -legacy'
    variants = reformulate(query, max_queries=10)
    assert len(variants) > 1
    expected = {"cheap car", "annual report"}
    for variant in variants:
        assert expected <= {phrase.casefold() for phrase in quoted_phrases(variant["text"])}
    synonym = next((variant for variant in variants if variant["strategy"] == "synonym"), None)
    if synonym:
        assert '"cheap car"' in synonym["text"]
