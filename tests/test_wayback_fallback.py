# -*- coding: utf-8 -*-
"""R-4: Wayback CDX dead-link recovery in the read path.

A dead page may be answered from its archive snapshot — always labeled
`archive:wayback` with its capture timestamp. A WALL (captcha, rate limit,
auth) is never routed around: those errors must reach the caller untouched.
"""
from __future__ import annotations

import types
from pathlib import Path

import pytest

from iralens.errors import (
    PageUnavailableError,
    RateLimitedError,
    VerificationRequiredError,
)
from iralens.search.providers.adapters import wayback
from iralens.sources import web

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "providers"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _ctx():
    return types.SimpleNamespace(config=None)


# ------------------------------------------------------------- pure parse
def test_parse_availability_from_fixture() -> None:
    snap = wayback.parse_availability(__import__("json").loads(_fixture("wayback_available.json")))
    assert snap == {"url": "https://web.archive.org/web/20250401120000/https://example.org/gone",
                    "timestamp": "20250401120000", "status": "200"}
    assert wayback.parse_availability({"archived_snapshots": {}}) is None


def test_parse_cdx_rows_from_fixture() -> None:
    rows = wayback.parse_cdx_rows(_fixture("wayback_cdx.json"))
    assert len(rows) == 2
    assert rows[0]["timestamp"] == "20250401120000"
    assert rows[0]["statuscode"] == "200"


def test_find_snapshot_no_snapshot_is_none_not_error(monkeypatch) -> None:
    monkeypatch.setattr("iralens.search.providers.adapters.wayback.fetch_url_text",
                        lambda *a, **k: '{"archived_snapshots": {}}')
    assert wayback.find_snapshot("https://example.org/gone") is None


# ---------------------------------------------------------- read path (R-4)
class _DeadSource(web.WebSource):
    def __init__(self):
        super().__init__()

    def _read_url_live(self, url, context, mode="auto", max_chars=20000):
        raise PageUnavailableError("gone", detail="http_404")


def test_dead_page_recovers_from_wayback_snapshot(monkeypatch) -> None:
    source = _DeadSource()
    snapshot = {"url": "https://web.archive.org/web/20250401120000/https://example.org/gone",
                "timestamp": "20250401120000", "status": "200"}
    monkeypatch.setattr("iralens.search.providers.adapters.wayback.find_snapshot",
                        lambda url: snapshot)
    monkeypatch.setattr(source, "_fetch_static",
                        lambda url, settings: ("# archived text\n\nbody", "direct"))
    artifact = source.read_url("https://example.org/gone", _ctx())
    assert artifact.retrieval_method == "archive:wayback"
    assert artifact.url == "https://example.org/gone"      # the requested page's identity
    assert artifact.metadata["archive"]["timestamp"] == "20250401120000"
    assert any("Wayback Machine" in w for w in artifact.warnings)
    assert "archived text" in artifact.content


def test_no_snapshot_reports_the_real_failure(monkeypatch) -> None:
    source = _DeadSource()
    monkeypatch.setattr("iralens.search.providers.adapters.wayback.find_snapshot",
                        lambda url: None)
    with pytest.raises(PageUnavailableError):
        source.read_url("https://example.org/gone", _ctx())


def test_archive_unreachable_reports_the_real_failure(monkeypatch) -> None:
    source = _DeadSource()

    def boom(url):
        raise PageUnavailableError("archive down")

    monkeypatch.setattr("iralens.search.providers.adapters.wayback.find_snapshot", boom)
    with pytest.raises(PageUnavailableError) as excinfo:
        source.read_url("https://example.org/gone", _ctx())
    assert excinfo.value.detail == "http_404"     # the ORIGINAL failure surfaces


def test_walls_are_never_archived_around(monkeypatch) -> None:
    """A captcha wall must reach the caller — no snapshot detour, ever."""
    calls = []
    monkeypatch.setattr("iralens.search.providers.adapters.wayback.find_snapshot",
                        lambda url: calls.append(url))

    class _Walled(_DeadSource):
        def _read_url_live(self, url, context, mode="auto", max_chars=20000):
            raise VerificationRequiredError("verify you are human")

    with pytest.raises(VerificationRequiredError):
        _Walled().read_url("https://example.org/wall", _ctx())
    assert calls == []

    class _Limited(_DeadSource):
        def _read_url_live(self, url, context, mode="auto", max_chars=20000):
            raise RateLimitedError("429")

    with pytest.raises(RateLimitedError):
        _Limited().read_url("https://example.org/limited", _ctx())
    assert calls == []


def test_wayback_fallback_is_configurable(monkeypatch) -> None:
    source = _DeadSource()
    monkeypatch.setattr("iralens.search.providers.adapters.wayback.find_snapshot",
                        lambda url: (_ for _ in ()).throw(AssertionError("must not be called")))
    ctx = types.SimpleNamespace(config={"wayback_fallback_enabled": False})
    with pytest.raises(PageUnavailableError):
        source.read_url("https://example.org/gone", ctx)


def test_snapshot_that_is_itself_a_wall_is_rejected(monkeypatch) -> None:
    """An archived interstitial (confident wall) is reported, never served."""
    source = _DeadSource()
    snapshot = {"url": "https://web.archive.org/web/20250401120000/https://example.org/gone",
                "timestamp": "20250401120000", "status": "200"}
    monkeypatch.setattr("iralens.search.providers.adapters.wayback.find_snapshot",
                        lambda url: snapshot)
    wall_html = ("<html><head><script src='https://challenges.cloudflare.com/"
                 "turnstile/v0/api.js'></script></head><body>Please verify you "
                 "are human</body></html>")
    monkeypatch.setattr(source, "_fetch_static",
                        lambda url, settings: (wall_html, "direct"))
    with pytest.raises(PageUnavailableError):
        source.read_url("https://example.org/gone", _ctx())
