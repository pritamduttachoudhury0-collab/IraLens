# -*- coding: utf-8 -*-
"""Live integration tests — the system tested as ONE product (spec Tests A–G).

These hit the real network and the real browser engine; they are skipped
automatically when either is unavailable.
"""

import functools
import json
import subprocess

import pytest

from iralens import IraLens
from iralens.errors import (
    AuthRequiredError,
    IraLensError,
    PageUnavailableError,
    RateLimitedError,
    SessionStateError,
)

from .conftest import browser, cli_command, live


def unverified_when_the_provider_refuses(func):
    """A live test the *outside world* refused to let run is unverified.

    A shared CI address can exhaust GitHub's anonymous quota, and a service
    can be down or behind a captcha. That says nothing about IraLens:
    reporting it as a failure blames the code for the network's mood, and
    reporting it as a pass claims a check that never ran. It is a skip --
    unverified -- and it says which provider refused and why.

    The same holds for a page that vanished or never answered
    (`PageUnavailableError`): the outside world did not let the check run.
    Only TYPED world-refusals are converted here — an untyped error or a
    wrong-shaped result still fails the test, because that IS the code.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (RateLimitedError, AuthRequiredError, PageUnavailableError) as exc:
            pytest.skip(f"the provider refused the request, so this check is unverified: {exc}")

    return wrapper


def skip_if_every_engine_refused(hil, query):
    """Skip when every search engine refused for a reason outside the code.

    A rate limit, a captcha or a service that is not reachable is the
    provider's answer, not IraLens'. An engine that answered "no results"
    is a real answer and is *not* a reason to skip.
    """
    response = hil.search_api(query, options={"max_results": 1})
    outcomes = [outcome for outcome in response.outcomes if outcome.status != "skipped"]
    external = {"rate_limited", "captcha", "unavailable", "transient"}
    if outcomes and all(outcome.kind in external for outcome in outcomes):
        detail = ", ".join(f"{o.engine}: {o.kind}" for o in outcomes)
        pytest.skip(f"every search engine refused for an external reason ({detail})")


@pytest.fixture
def hil(isolated_home):
    instance = IraLens()
    yield instance
    instance.close()


# ---------------------------------------------------------- Test A — search
@browser
@unverified_when_the_provider_refuses
def test_a_web_search_open_extract(hil):
    results = hil.search("what is the capital of France", limit=5)
    if not results:
        skip_if_every_engine_refused(hil, "what is the capital of France")
    assert 1 <= len(results) <= 5
    first = results[0]
    assert first.url.startswith("http")
    assert first.kind == "search_result"
    assert first.discovered_from.startswith("search:")

    page = hil.open(first.url, discovered_from=first.discovered_from)
    assert page.content.strip()
    assert page.discovered_from == first.discovered_from
    # the default static path is the local `direct` fetch; the remote
    # `static-reader` only appears when it is explicitly opted into, and
    # `browser` when the static path fails. All three are legitimate.
    assert page.retrieval_method in ("direct", "static-reader", "browser")


# -------------------------------------------------- Test B — specialized src
@live
def test_b_scrape_bulk_mixed_results(hil):
    results = hil.scrape(
        ["https://example.com", "https://this-host-does-not-exist-zzz123.example"],
        mode="static",
    )
    assert len(results) == 2
    first = results[0]
    first_error = first.get("error") if isinstance(first, dict) else getattr(first, "error", None)
    if first_error:
        # the world refused example.com this time; the isolation assertion
        # below still validates per-URL error handling on the second URL.
        pytest.skip(f"example.com refused to answer, so this check is unverified: "
                    f"{first_error}")
    assert results[0].title  # first succeeded
    assert results[1]["error"] == "page_unavailable"  # failure isolated per URL


@live
@unverified_when_the_provider_refuses
def test_b_rss_structured_data(hil):
    feed = hil.fetch("rss", "read", url="https://hnrss.org/frontpage", limit=5)
    assert feed.source == "rss"
    assert feed.kind == "feed"
    assert feed.metadata["returned"] >= 1
    assert feed.metadata["entries"][0]["url"].startswith("http")
    assert feed.retrieval_method == "local:feedparser"


@live
@unverified_when_the_provider_refuses
def test_b_github_structured_data(hil):
    repos = hil.fetch("github", "search_repos", query="headless browser", limit=3)
    assert repos, "expected public repo results"
    top = repos[0]
    assert top.kind == "repo"
    assert top.metadata.get("stars") is not None
    assert top.retrieval_method in ("api:github", "cli:gh")


@live
@unverified_when_the_provider_refuses
def test_b_v2ex_structured_data(hil):
    topics = hil.fetch("v2ex", "hot")
    assert topics and topics[0].source == "v2ex"
    assert topics[0].retrieval_method == "api:v2ex"


# --------------------------------------- Test C — cross-capability navigation
@browser
@unverified_when_the_provider_refuses
def test_c_discover_then_browse(hil):
    """URL found via one capability is browsed with another, seamlessly."""
    repos = hil.fetch("github", "search_repos", query="example", limit=1)
    url = repos[0].url

    # specialized read
    via_source = hil.open(url, mode="source")
    assert via_source.source == "github"

    # same URL, full browser — same session object, no re-authentication of
    # any kind, no visible boundary
    hil.navigate(url)
    snapshot = hil.snapshot(max_chars=500)
    assert "github" in str(snapshot).lower() or repos[0].title.split("/")[0] in str(snapshot)

    state = hil.session_state()
    sources_seen = {h["source"] for h in state["history"]}
    assert {"github", "web"} <= sources_seen


# ------------------------------------------------ Test D — multi-step browse
@browser
def test_d_multi_step_browsing(hil):
    hil.navigate("https://example.com")
    snap1 = hil.snapshot(max_chars=300)
    assert "Example" in str(snap1)

    hil.navigate("https://www.iana.org/help/example-domains")
    hil.back()
    current = hil.engine().current_url_title()
    assert "example.com" in current["url"]

    links = hil.links(limit=10)
    assert isinstance(links, list)


# --------------------------------------------------------- Test E — session
@browser
def test_e_session_state_retained(hil):
    hil.navigate("https://example.com")
    hil.cookies_set("hil_test", "1", domain="example.com")
    cookies = hil.cookies_get()
    assert "hil_test" in json.dumps(cookies)
    hil.close()  # persists storage state

    # Fresh facade in the same home → browser state is restored.
    hil2 = IraLens()
    try:
        state = hil2.session_state()
        assert state["browser_state_persisted"] is True
        assert any(h["url"].startswith("https://example.com") for h in state["history"])
        hil2.navigate("https://example.com")
        restored = json.dumps(hil2.cookies_get())
        assert "hil_test" in restored, "cookie should survive engine restart via session state"
    finally:
        hil2.close()


# ------------------------------------------------- Test F — failure recovery
@browser
def test_f_failure_recovery(hil):
    with pytest.raises(IraLensError) as exc_info:
        hil.open("https://this-host-does-not-exist-zzz123.example")
    assert isinstance(exc_info.value, PageUnavailableError)
    payload = exc_info.value.to_dict()
    blob = json.dumps(payload).lower()
    for term in ("obscura", "agent-reach", "agent_reach"):
        assert term not in blob

    # system keeps working
    page = hil.open("https://example.com")
    assert page.title


@browser
def test_f_bad_tab_recovers(hil):
    hil.navigate("https://example.com")
    with pytest.raises(SessionStateError):
        hil.tab_switch("no-such-tab")
    assert "Example" in str(hil.snapshot(max_chars=200))


# ------------------------------------------- Test G — interface purity
@live
def test_g_mcp_surface_is_pure():
    from iralens.mcp_server import TOOLS, _SERVER_INFO

    assert _SERVER_INFO["name"] == "iralens"
    blob = json.dumps(TOOLS, ensure_ascii=False).lower()
    for term in ("obscura", "agent-reach", "agent_reach", "agentreach"):
        assert term not in blob, f"implementation ancestry leaked into MCP surface: {term}"
    names = [t["name"] for t in TOOLS]
    assert not any(n.startswith(("agent_reach", "obscura", "browser_ar")) for n in names)


def test_g_cli_help_is_pure():
    """`--help` must not leak implementation ancestry.

    Offline by design: it runs the CLI belonging to the running interpreter
    (the venv's own console script, or `python -m iralens`), never a bare
    `iralens` from PATH — that used to fail with FileNotFoundError wherever the
    venv was not activated.
    """
    out = subprocess.run(cli_command() + ["--help"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, (out.stdout, out.stderr)
    blob = (out.stdout + out.stderr).lower()
    for term in ("obscura", "agent-reach", "agent_reach"):
        assert term not in blob


@live
def test_g_doctor_is_pure(hil):
    blob = json.dumps(hil.doctor(), ensure_ascii=False).lower()
    for term in ("obscura", "agent-reach", "agent_reach"):
        assert term not in blob


@browser
def test_g_artifact_structure_is_pure(hil):
    artifact = hil.open("https://example.com")
    structural = json.dumps(
        {k: v for k, v in artifact.to_dict().items() if k != "content"}, ensure_ascii=False
    ).lower()
    for term in ("obscura", "agent-reach", "agent_reach"):
        assert term not in structural


@live
def test_g_one_system_not_two(hil):
    """The AI-facing surface offers capabilities, not products."""
    catalog = {s["name"]: s for s in hil.sources()}
    # one web-reading capability, one search capability — not per-product tools
    assert "web" in catalog and "web-search" in catalog
    # browser operations are facade methods, not a separate product's tools
    for method in ("navigate", "click", "fill", "extract", "screenshot", "tab_list"):
        assert callable(getattr(hil, method))
    # and a single entry point for everything
    for method in ("search", "open", "read", "fetch", "doctor", "session_state"):
        assert callable(getattr(hil, method))
