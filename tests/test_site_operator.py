# -*- coding: utf-8 -*-
"""The `site:` operator must never be silently ignored (T5).

Measured behaviour before this fix was bimodal and dangerous:
`site:docs.python.org` worked, while `site:*.gov.in ...` matched no operator
at all (the regex required an alphanumeric first character) so ten off-topic
results from .edu/.com hosts were returned as if the scope had been applied.
These tests pin the contract: compliant results pass, a scope nothing
satisfies is a typed failure, and a wildcard scope is honoured or reported —
never dropped quietly.
"""

from __future__ import annotations

import pytest

from iralens.cache import ResponseCache
from iralens.reliability import ConcurrencyGate
from iralens.search import SearchEngine
from iralens.search.engines.base import SearchBackend
from iralens.search.queryplan import compile_query
from iralens.search.querytext import parse_site_scopes
from iralens.search.schema import FilterError, SearchHit, SearchOptions
from iralens.settings import Settings


class TableBackend(SearchBackend):
    name = "bing"

    def __init__(self, rows):
        self.rows = rows

    def search(self, query, filters, limit, context, *, offset=0):
        return [SearchHit(title=t, url=u, snippet=s, engine=self.name,
                          position=i + 1, query=query)
                for i, (t, u, s) in enumerate(self.rows)]


def _engine(tmp_path, rows):
    settings = Settings(search_engines=("bing",), search_min_engines=1,
                        search_mesh_enabled=False, search_adaptive_queries=False)
    return SearchEngine(settings, backends={"bing": TableBackend(rows)},
                        cache=ResponseCache(tmp_path / "cache"),
                        gate=ConcurrencyGate(2, 1.0))


def _search(engine, query):
    return engine.search(query, options=SearchOptions(cache="bypass"))


OFF_SCOPE = [
    ("Solar rooftop subsidy guide", "https://it.stonybrook.edu/solar", "solar rooftop subsidy"),
    ("Rooftop subsidy Assam solar panels", "https://saurenergy.com/assam", "solar rooftop subsidy Assam"),
    ("Solar energy programs", "https://www.energy.gov/solar", "solar rooftop subsidy"),
    ("Solar rooftop definition", "https://www.britannica.com/science/solar", "solar rooftop"),
]


# ------------------------------------------------------------------ compile
def test_wildcard_site_scope_compiles_to_suffix_domain():
    plan = compile_query("site:*.gov.in solar rooftop subsidy Assam")
    assert plan.site_scopes == ("gov.in",)
    assert plan.wildcard_site_scopes == ("*.gov.in",)
    assert plan.provider_query == "solar rooftop subsidy Assam"
    assert plan.filters.include_domains == ("gov.in",)
    assert "site" in plan.compiled_operators


def test_wildcard_scope_verification_matches_suffix_not_lookalikes():
    plan = compile_query("site:*.gov.in solar")
    assert plan.verify_result({"url": "https://mnre.gov.in/scheme"})["constraints"]["site"]["status"] == "PASS"
    assert plan.verify_result({"url": "https://www.energy.gov/solar"})["constraints"]["site"]["status"] == "FAIL"
    assert plan.verify_result({"url": "https://it.stonybrook.edu/x"})["constraints"]["site"]["status"] == "FAIL"
    assert plan.verify_result({"url": "https://gov.in.evil.example/x"})["constraints"]["site"]["status"] == "FAIL"


def test_malformed_site_operator_fails_loudly():
    with pytest.raises(FilterError, match="unsupported site:"):
        compile_query("site: solar rooftop")


def test_querytext_site_parsing_accepts_wildcard():
    scopes, cleaned = parse_site_scopes("site:*.gov.in solar rooftop")
    assert scopes == ["gov.in"]
    assert cleaned == "solar rooftop"


# ------------------------------------------------------------------- engine
def test_compliant_results_pass_and_scope_reports_satisfied(tmp_path):
    rows = OFF_SCOPE + [
        ("Solar rooftop subsidy in Assam", "https://docs.python.org/3/solar.html",
         "solar rooftop subsidy Assam scheme details"),
    ]
    resp = _search(_engine(tmp_path, rows),
                   "site:docs.python.org solar rooftop subsidy Assam")
    assert resp.results, "the compliant result must be returned"
    assert all(r.url.startswith("https://docs.python.org/") for r in resp.results)
    assert resp.no_results_reason == "none"
    site_scope = resp.filters["query_plan"]["verification"]["site_scope"]
    assert site_scope["outcome"] == "satisfied"
    assert site_scope["satisfied_results"] == len(resp.results)
    assert resp.to_dict()["degradation"]["site_scope_outcome"] == "satisfied"


def test_unsatisfied_scope_is_a_typed_failure_not_silence(tmp_path):
    resp = _search(_engine(tmp_path, OFF_SCOPE),
                   "site:nytimes.com solar rooftop subsidy Assam")
    assert resp.results == []
    assert resp.no_results_reason == "site_scope_unsatisfied"
    assert resp.shortfall_reason == "site_scope_unsatisfied"
    site_scope = resp.filters["query_plan"]["verification"]["site_scope"]
    assert site_scope["outcome"] == "unsatisfied"
    assert site_scope["scopes"] == ["nytimes.com"]
    degradation = resp.to_dict()["degradation"]
    assert degradation["site_scope_outcome"] == "unsatisfied"
    assert degradation["site_scopes"] == ["nytimes.com"]
    assert "site: scope unsatisfied" in resp.summary


def test_wildcard_scope_never_returns_off_scope_hosts(tmp_path):
    resp = _search(_engine(tmp_path, OFF_SCOPE),
                   "site:*.gov.in solar rooftop subsidy Assam")
    assert resp.results == []
    assert resp.no_results_reason == "site_scope_unsatisfied"
    site_scope = resp.filters["query_plan"]["verification"]["site_scope"]
    assert site_scope["wildcard_scopes"] == ["*.gov.in"]
    assert site_scope["outcome"] == "unsatisfied"


def test_wildcard_scope_returns_suffix_domain_results(tmp_path):
    rows = OFF_SCOPE + [
        ("Assam solar rooftop subsidy scheme", "https://mnre.gov.in/scheme/assam",
         "solar rooftop subsidy Assam official scheme"),
    ]
    resp = _search(_engine(tmp_path, rows),
                   "site:*.gov.in solar rooftop subsidy Assam")
    assert resp.results
    assert all(r.url.startswith("https://mnre.gov.in/") for r in resp.results)
    site_scope = resp.filters["query_plan"]["verification"]["site_scope"]
    assert site_scope["outcome"] == "satisfied"
    assert site_scope["wildcard_scopes"] == ["*.gov.in"]
