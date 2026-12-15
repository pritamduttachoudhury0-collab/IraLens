# -*- coding: utf-8 -*-
"""M1 diagnosis: DDG/Mojeek walls are classified as walls — typed, circuit-open,
honest. Nothing in the mesh depends on these two lanes being healthy.

What is OURS (and is tested here): a wall page must classify as a block, never
as "no results" and never as "layout_changed"; the backend must raise the
typed refusal so the fallback chain and the circuit breaker see the truth.
What is THE PROVIDER'S: serving the wall at all from shared addresses. That
is reported as a wall and routed around by mesh diversity — never bypassed.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from iralens.errors import SourceUnavailableError
from iralens.search.engines import duckduckgo, mojeek
from iralens.search.schema import SearchFilters

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "search"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_ddg_anomaly_page_is_a_captcha_wall_not_empty() -> None:
    page = duckduckgo.parse_results_page(_fixture("ddg_captcha.html"))
    assert page.hits == []
    assert page.block == "captcha"
    assert page.looks_like_serp is False


def test_ddg_backend_raises_typed_wall_refusal(monkeypatch) -> None:
    monkeypatch.setattr("iralens.search.engines.duckduckgo.fetch_serp_html",
                        lambda *a, **k: _fixture("ddg_captcha.html"))
    backend = duckduckgo.DuckDuckGoBackend()
    with pytest.raises(SourceUnavailableError) as excinfo:
        backend.search("q", SearchFilters.build(), 5, None)
    assert excinfo.value.detail == "captcha"
    assert "blocked" in excinfo.value.message


def test_mojeek_rate_limit_page_is_typed_not_empty() -> None:
    page = mojeek.parse_results_page(_fixture("mojeek_blocked.html"))
    assert page.hits == []
    assert page.block == "rate_limited"


def test_mojeek_backend_raises_typed_wall_refusal(monkeypatch) -> None:
    monkeypatch.setattr("iralens.search.engines.mojeek.fetch_serp_html",
                        lambda *a, **k: _fixture("mojeek_blocked.html"))
    backend = mojeek.MojeekBackend()
    with pytest.raises(SourceUnavailableError) as excinfo:
        backend.search("q", SearchFilters.build(), 5, None)
    assert excinfo.value.detail == "rate_limited"


def test_real_serp_fixtures_still_parse() -> None:
    """The diagnosis must not break the healthy path: existing fixtures parse."""
    page = duckduckgo.parse_results_page(_fixture("ddg_results.html"))
    assert page.hits and page.block is None
    empty = duckduckgo.parse_results_page(_fixture("ddg_empty.html"))
    assert empty.hits == [] and empty.block is None
