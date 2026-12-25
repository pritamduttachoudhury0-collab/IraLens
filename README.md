# IraLens

**One honest Internet-access layer for AI agents.**

[![CI](https://github.com/pritamduttachoudhury0-collab/IraLens/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/pritamduttachoudhury0-collab/IraLens/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![Version](https://img.shields.io/badge/version-0.4.0-informational)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/python-%E2%89%A53.10-blue)](pyproject.toml)

IraLens lets an AI agent search the web, read pages and documents, drive a
real browser, and reach specialized platforms — through one CLI, one Python
API, and one MCP server, with one data model, one session state store behind
it all, one error taxonomy, and no inventiveness: when something cannot be
done or has not been verified, IraLens says so instead of papering over it.
A deterministic research layer on top plans queries, reads sources, and
produces cited reports with no model required. Task mode sits above search:
it turns requests into deliverables, asks one clarification when needed,
and verifies requirements from read source passages.

```
AI agent
   ↓
IRALENS            ← CLI · Python API · MCP server · HTTP service
   ↓
The Internet       ← search engines · pages & PDFs · browser · platforms
```

## Why IraLens

- **Free to run.** Web search works out of the box with no paid API key —
  public search endpoints, Wikimedia's official API, or your own self-hosted
  SearXNG. A paid key you already have can be added as an optional emergency
  fallback; it is never required and never called unless you configure it.
- **Works with your own setup.** Local-first: pages are fetched and extracted
  on your machine, session state and caches live in `~/.iralens`, and nothing
  is sent to the project authors. `yt-dlp` is installed as a dependency; `gh`
  and OCR binaries are optional, and the browser engine is bundled.
- **Safe by default.** An SSRF guard on every URL, redirect-validated
  DNS-pinned fetches, response caps and deadlines, credentials scrubbed from
  errors, and Internet content always flagged as untrusted data — never
  instructions.
- **Honest about limits.** Every search reports per-engine outcomes; every
  failure is a typed error with a reason; every limit is documented in
  [KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md). `iralens doctor` always tells
  the truth about what works right now.

## Quick start

Three commands on Linux or macOS (Python 3.10+):

```bash
git clone https://github.com/pritamduttachoudhury0-collab/IraLens.git && cd IraLens && ./scripts/setup.sh
source .venv/bin/activate
iralens doctor
```

`setup.sh` creates the virtualenv, installs IraLens, and runs a health
check. `doctor` shows exactly what is available on your machine. Then:

```bash
iralens search "solar cell efficiency" --limit 5
iralens read "https://arxiv.org/pdf/1706.03762"
iralens research "What efficiency did solar panels reach in 2025?" --rounds 2
iralens task "Find five solar panel suppliers shipping to Assam" --json
```

Windows setup is provided (`scripts/setup.ps1`) and is untested. The
checkout is the latest developed version; to install the same code without
cloning:

```bash
pip install "iralens @ git+https://github.com/pritamduttachoudhury0-collab/IraLens.git"
```

The package is not on PyPI yet — the release artifacts are built and
attached to every GitHub release, and the publish workflow is in the
repository, but the upload needs the project's PyPI account
(`docs/releasing.md`). Full guide:
[docs/getting-started.md](docs/getting-started.md).

## Features

| Feature | What you get |
|---|---|
| **Search** | Keyless defaults: Bing and Mwmbl, with Wikipedia as a supplemental source. Brave public HTML, Marginalia, DuckDuckGo, Mojeek and Google public HTML remain configurable opt-ins; recent nightly captures repeatedly saw CAPTCHA, rate-limit or timeout responses from the first three on the CI network, so they are not dependable defaults. A private SearXNG is inserted only when configured. The mesh also supports Common Crawl (`site:`) and optional keyed free tiers (Brave, Tavily, Google PSE). Search reports per-provider attempts, failures, final contributions and shared-budget exhaustion; no paid key is required. Intent-routed news and specialist APIs, adaptive query forms, dedup and explainable ranking remain available. Availability depends on network and provider policy; see `KNOWN_LIMITATIONS.md`. |
| **News** | News-shaped queries route Bing/Google News RSS, curated publisher feeds and GDELT; results carry real publication dates (kept apart from revision, index-seen and retrieval dates), are page-verified where possible, and are grouped into **stories** with an event timeline and coverage-trend signals. Archive questions ("in 2019", "between 2019 and 2021") route to **publisher sitemaps** instead of recent-only indexes. Regional queries reach local outlets directly — e.g. Assam and Northeast India. A site demanding human verification is reported as `verification_required`, never bypassed. Live relevance measured at **4/25 genuine** on the frozen 25-query set (2026-12-14, freshness 25/25 — relevance is the open dimension); see the measured table and `KNOWN_LIMITATIONS.md`. |
| **Page reading** | Any URL through specialized readers → fast local static extraction → local browser fallback for JS-heavy pages, with typed errors (`http_403`, `soft_404`, `antibot_challenge`, …) that say exactly what happened. A dead page may be answered by its **Wayback Machine** snapshot — always labelled `archive:wayback` with the capture date; walls are never archived around. |
| **Documents** | PDF text extraction with ligature/hyphen normalization and a 20 MB cap; scanned PDFs get automatic **local** OCR when `pdftoppm` + `tesseract` are installed — never uploaded. |
| **Browser** | Integrated native browser engine (`iralens._internal.browser_engine`, V8 + HTML5 DOM): navigate, snapshot, click, fill, extract, evaluate JS, tabs, RFC 6265 cookies, storage state. Bundled out of the box with zero runtime binary downloads; optional stealth tier (one coherent browser identity, off by default); stdio-only control. Human handoff is on by default (`handoff=ask`); it pauses CAPTCHA/bot checks for an operator and refetches in the same session before reporting success. Use `handoff=off` to disable it. |
| **API** | Single-node HTTP service (`iralens serve`): native `/v1/search`, `/v1/tasks` and `/v1/read`, a Serper-compatible `/search` for a base-URL swap, authenticated metrics, mandatory token on non-loopback binds. |
| **Research mode** | Bounded multi-round runs that plan queries, read top sources, flag possible contradictions, and return cited statements with a provenance graph and a replayable trace — deterministic by default. |
| **Task mode** | Above search: deliverables, clarification, exact entity resolution, authoritative passage verification, recovery, and resumable partial outcomes. Five names are not five verified suppliers shipping to Assam. Browser-free by default; see [docs/tasks.md](docs/tasks.md). |
| **Safety** | SSRF guards on every URL and inside the engine, DNS-pinned fetches, content-injection flags that demote but never silently drop, credentials in owner-only config scrubbed from all output. |

Specialized sources — GitHub, YouTube, RSS, V2EX, plus Twitter/X, Reddit,
Bilibili, XiaoHongShu, LinkedIn, Xueqiu, Boss直聘, Facebook, and Instagram
with your own credentials — each report honest health status with
multi-backend fallbacks. Per-capability status:
[docs/getting-started.md](docs/getting-started.md#capability-status).

## Architecture

```
                    ┌────────────────────────────────────────────┐
  AI agent ───────► │  facade · CLI · MCP server · HTTP service  │
                    ├────────────────────────────────────────────┤
                    │  search: keyless engines, fallback, dedup, │
                    │  ranking, filters, persistent circuit state│
                    │  read: static → PDF/OCR → browser render   │
                    │  task: deliverable → evidence → verification│
                    │  research: planner → evidence → citations  │
                    │  guards: SSRF · DNS pinning · injection    │
                    │  flags · budget caps · credential hygiene  │
                    ├────────────────────────────────────────────┤
                    │  unified Artifact model · session · errors │
                    └────────────────────────────────────────────┘
                                       │
            search engines · web pages & PDFs · platforms · browser engine
```

Module-level detail: [ARCHITECTURE.md](ARCHITECTURE.md). Design rationale:
[DECISIONS.md](DECISIONS.md).

## Examples

### CLI

```bash
iralens search "rust headless browser" --limit 5 --json
iralens search-api "solar cell efficiency" --include-domain nrel.gov --cache bypass --timeout 10
iralens task "Find five solar panel suppliers shipping to Assam" --json
iralens open https://github.com/owner/repo          # source-aware open
iralens read https://example.com --max-chars 8000
iralens navigate https://example.com && iralens click "a" && iralens extract '{"links[]": "a"}'
iralens fetch github search_repos query=cdp limit=5
iralens sources                                     # capability catalog
iralens doctor                                      # per-capability health
iralens session                                     # session state
iralens mcp                                         # start the MCP server
iralens serve                                       # HTTP API on 127.0.0.1:8000
```

Commands that return data accept `--json` (stable exit codes: 0 ok — including
an honest zero-results answer — 2 caller error, 3 internal error, 4 every
search engine failed, 130 interrupted).

### Python

```python
from iralens import IraLens

with IraLens() as lens:
    results = lens.search("distributed consensus", limit=5)
    if results:
        page = lens.read(results[0].url)
        print(page.content)
    report = lens.research("What efficiency did solar panels reach in 2025?",
                           options={"max_rounds": 2})
    print(report.render_text())
    task = lens.task("Find five solar panel suppliers shipping to Assam")
    print(task.status, task.progress)
```

### MCP

```json
{ "mcpServers": { "iralens": { "command": "iralens", "args": ["mcp"] } } }
```

54 tools (`search`, `search_api`, `task`, `research`, `read`, `open`, `navigate`,
`source_fetch`, `doctor`, …) over stdio; tool errors are typed JSON.

### HTTP API and the paid-style swap

```bash
export IRALENS_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
iralens serve                                         # or: IRALENS_API_HOST=0.0.0.0 iralens-api
curl -H "Authorization: Bearer $IRALENS_API_KEY" -H 'Content-Type: application/json' \
  -d '{"query":"solar cell efficiency","max_results":5}' http://localhost:8000/v1/search
```

A client built against a Serper-style endpoint can swap providers by changing
**only its base URL and key**:

```python
# before: base "https://google.serper.dev", key = paid key
# after:  base "https://<your-host>",       key = your IraLens token
requests.post(f"{base}/search", headers={"X-API-KEY": key}, json={"q": q, "num": 10})
```

`POST /search` answers `{"q", "num"}` with `organic` results plus an `iralens`
diagnostics object. Coverage is general web search only; proprietary Google
features (knowledge graph, verticals, direct-answer cards) are intentionally
not synthesized. Full reference: [docs/api.md](docs/api.md). A Docker Compose
stack with a private SearXNG is included — build and verify it on your host;
see [docs/deployment.md](docs/deployment.md).

## Measured results

Only measured numbers, each dated with its evidence. Anything not measured
says so.

<!-- measured:begin -->
| What | Result | Date | Evidence |
|---|---|---|---|
| Integrated offline + local-fixture suite (Python 3.11, local) | **1,310 passed, 15 skipped, 0 failed; 77.47% coverage**. Live tests were not enabled; the skips are not passes. | 2026-12-25 | `python -m pytest -q --cov=iralens --cov-report=term --cov-fail-under=76` |
| Offline + local-fixture test suite (Python 3.11) | **1187 passed, 1 skipped, 0 failed** in CI (Python 3.10–3.13 matrix, run 49483191337; includes 15 live integration tests in the egress legs). Local offline: 1172 passed, 1 skipped. Coverage floor 76 enforced in CI. | 2026-12-15 | `pytest -q --cov=iralens` in CI `49483191337`; local `pytest -q` |
| Provider mesh live gate (M1), CI canary — general indexes solo + keyless replacement | **2 of 3 general indexes at solo >= threshold: bing 0.95, mwmbl 0.9833** (canary run 49474942590). Not measured at threshold: duckduckgo 0.0 (captcha wall), mojeek 0.0 (403 wall), marginalia 0.0 (API timeout from CI), stract — lane retired (service defunct, verified 2026-12-15). availability 1.0, quality_dev 0.7714, quality_heldout 0.8167, keyless replacement rate 0.785 (target >= 0.87, not yet met). First mesh-chain run measured mwmbl 0.0 until a real-capture fixture exposed our parser bug (segment-valued title/extract); fixed and re-measured. | 2026-12-15 | `Nightly mesh canary` workflow (label-triggered) runs 49468054838 / 49470422259 / 49474942590; fixtures in `benchmarks/fixtures/captured/` |
| Provider mesh live gate (M1), scheduled main-branch CI canary | **1 general index at solo >= 0.8: Mwmbl 0.9833**; Bing 0.0, availability 1.0, dev quality 0.7643, held-out quality 0.7833, free-keyless replacement 0.77. The gate failed; it is not a claim about the integrated branch. | 2026-12-24 | [Nightly mesh canary 51563287355](https://github.com/pritamduttachoudhury0-collab/IraLens/actions/runs/51563287355) · `benchmarks/fixtures/captured/` |
| Task-first 3,000-task synthetic burst (offline harness) | **2,400 finished, 600 intentionally documented-not-found; 3,000/3,000 rule checks passed**. No live paid comparison or sustained browser-free trial; not a replacement or 100% claim. | 2026-12-25 | `python benchmarks/run_task_benchmark.py --self-test --tasks 3000 --concurrency 20 --burst-size 25` · [task benchmark guide](benchmarks/README.md#task-first-finished-task-benchmark) |
| Recent news, frozen 25-query live set (current code, audit runner) | **4/25 genuine** — 25/25 fresh, so relevance is the failing dimension, never freshness; no row claims the old 20/20 | 2026-12-14 | `python benchmarks/run_recent_news.py` |
| Offline + local-fixture test suite (Python 3.11, pre-M0 baseline) | **843 passed, 14 skipped, 0 failed** | 2026-10-19 | `tests/` · [error register](docs/audit/ERROR_REGISTER.md) |
| Offline + local-fixture test suite (Python 3.11, pre-0.3.1 baseline) | **644 passed, 14 skipped, 0 failed** | 2026-10-18 | `tests/` (recorded before the 0.3.1 remediation) |
| 0.3.1 remediation regression suite (F-01…F-08: 6 new modules, 8 HTML fixtures, 110 tests) | **110 passed, 0 failed, 0 skipped** — all offline and deterministic | 2026-10-18 | `tests/test_extraction_main_content.py` · `test_launcher_immutability.py` · `test_executable_discovery.py` · `test_health_reporting.py` · `test_docs_runtime_agreement.py` · `test_search_date_provenance.py` |
| Retrieval-trust regression suite (IraPulse gaps F-02, F-03, F-05, F-08, F-09: degradation reporting, relevance gating, answer-passage snippets, health circuits, conflict surfacing) | **36 passed, 0 failed, 0 skipped** — all offline and deterministic | 2026-10-18 | `tests/test_retrieval_quality_fixes.py` |
| Audit acceptance suite (17 offline checks, inverted so each asserts the defect is gone) | **17/17** | 2026-10-19 | `python benchmarks/acceptance_17.py` |
| Scraping test (read/extract probes: budget, main content, JS shell, script leakage, typed 429, block classification, cache provenance, concurrent saves, typed refusal) | **12/12** | 2026-10-19 | `python benchmarks/run_scraping.py` |
| Frozen 3,000-query corpus through the engine (offline pipeline) | **14,262/14,262 clean**; the same corpus re-scored from the audit's own captured baseline run shows 8,435 code-caused and 5,223 external failures out of 31,264 checks, every code-caused family now fixed | 2026-10-19 | `python benchmarks/run_audit3000.py --offline-pipeline` · `--replay` |
| Projected 3,000-query score, each number traced to the fix that produces it | **3,000/3,000** with no code-caused failure; **2,955/3,000** with no defect at all; **1,637/3,000** under the strictest reading — a projection, not a measurement | 2026-10-18 | `python benchmarks/project_score.py` |
| Retrieval quality against **live providers**, results read by hand | the `focus` query form returns **7/7** on-target for the nginx question where the loose engine returns **0/10** for the full question; the coverage metric agrees with the human labels in **10/10** captures (6/10 before the fix) | 2026-10-18 | `python benchmarks/ab_query_forms.py` |
| Subject/request split, scored against the corpus's own recorded topics | **2,622 / 2,950 = 88.88%** recovered exactly; the request lexicon scores **89.15%** on a held-out half | 2026-10-18 | `python benchmarks/measure_focus_split.py` · `derive_request_markers.py` |
| A query that names a page is **read**, not searched for | the 9 of the corpus's 130 URL queries the sandbox can reach go from coverage `low` to `good` in **9/9** cases; the rest need egress the sandbox does not have | 2026-10-18 | `python benchmarks/measure_shape_ranking.py` · [error register](docs/audit/ERROR_REGISTER.md) (E-39) |
| The request shape's **kind of source** is honoured in the ranking | the top result changes in 32 of the 1,250 questions that ask for a kind of source — 5 of those changes for the better, 3 for the worse | 2026-10-18 | `python benchmarks/measure_shape_ranking.py --sweep` |
| Lint (`ruff --select E9,F,B`) + types (`mypy`) | clean; 92 source files typed | 2026-10-19 | `ruff check --select E9,F,B .` · `mypy iralens` |
| Local browser performance/memory (10 browser opens: 5 static + 5 JS fixtures) | 0.343 s total (0.034 s/open); 136.9 MB sampled process-tree RSS; baseline 0.3.1 measured 0.328 s and 136.5 MB under the same fixture, so no material regression was observed | 2026-10-19 | local `ThreadingHTTPServer` fixture; see [0.3.5 release report](docs/RELEASE_0.3.5_REPORT.md) |
| Lint (`ruff --select E9,F,B`) + types (`mypy`), pre-search additions | clean; 83 source files typed | 2026-10-18 | [error register](docs/audit/ERROR_REGISTER.md) |
| Lint (`ruff --select E9,F,B`) + types (`mypy`), 0.3.1 | **clean; 83 source files typed** | 2026-10-18 | `ruff check --select E9,F,B .` · `mypy iralens` |
| Evidence-driven search improvement (D1–D8) | Ranking/intent, script handling, degradation, date provenance and security regressions covered offline; live quality P@5, 100-page real extraction and live engine resilience **NOT MEASURED** in restricted egress | 2026-10-17 | [final report](docs/improvements/FINAL_REPORT.md) · frozen 300-query holdout in `benchmarks/holdout/` |
| Live 3,000-query run (frozen corpus, live engines) | **NOT MEASURED** — the verification environment reaches only package indexes and GitHub, so the provider-side captchas and throttles could not be exercised; the runner reports `not_run` with the reason | — | `python benchmarks/run_audit3000.py --live` |
| Lint (`ruff --select E9,F,B`) + types (`mypy`) | clean; 74 source files typed | 2026-10-17 | [final verification](docs/audits/final-verification.md) |
| Full suite on an open network | **416 passed, 0 failed**; DuckDuckGo 15/15 and Bing 15/15 independent live queries | 2026-10-14 | [audit](docs/audits/paid-search-replacement-audit-2026-10-14.md) |
| Search quality (100-query audit slice) | exact-site top-3 **24/25**; facts top-10 **25/25**; recent news **20/20** | 2026-10-14 | [audit](docs/audits/paid-search-replacement-audit-2026-10-14.md) |
| Research accuracy (12 questions) | **12/12** correct answer present; **0 invented citations** | 2026-10-14 | [audit](docs/audits/paid-search-replacement-audit-2026-10-14.md) |
| Page reading (60-page audit, pre-repair code) | **33/60 (55%)** — measured before the reading repairs; the repair set is regression-tested, the live re-run is not yet verified | 2026-10-14 | [audit](docs/audits/paid-search-replacement-audit-2026-10-14.md) · [triage](docs/audits/page-read-triage-2026-10-14.md) |
| Load (pre-repair code) | median 1.44 s; 20-way burst p95 18.8 s — **failed** the <6 s target, which is why the concurrency rework exists | 2026-10-14 | [audit](docs/audits/paid-search-replacement-audit-2026-10-14.md) |
| Ranking scorer (synthetic 20-case set) | Historical 2026-10-09 run: MRR 0.875 → 0.975; after 2026-10-17 evidence-driven changes: MRR **0.925**, nDCG@5 **0.945** vs legacy 0.875 / 0.908. Synthetic only, not live search quality. | 2026-10-17 | `tests/test_ranking_benchmark.py` · [final report](docs/improvements/FINAL_REPORT.md) |
| Keyless vs paid-key paired search quality (313 paired queries, live) | **79.5% (249/313)** keyless replacement — 10.5 points below the 90% target; reported, not rounded up | 2026-12-14 | `python benchmarks/reference_api.py` · [benchmark definition](BENCHMARKS.md) |
| Frozen acceptance benchmark (200 queries / 100 URLs, 3 consecutive passes) | not yet verified — awaits an open-network run | — | [BENCHMARKS.md](BENCHMARKS.md) |
| Paid-provider parity | not yet verified — no provider key has been supplied | — | [benchmarks/README.md](benchmarks/README.md) |
| Keyless paid-key replacement on the frozen 200-query gold set | **NOT MEASURED** — the `free_replacement_rate` counts only gold top-5 hits without a paid-backup attempt; the 90% target is not claimed | — | `python benchmarks/run_benchmark.py --search --no-benchmarks-md --network home` · [benchmark definition](BENCHMARKS.md) |
| GitHub public REST adapter (read-only smoke) | SciPy latest-release query returned **6** public release hits; a transport smoke only, not a relevance score | 2026-10-19 | `site:github.com/scipy/scipy latest release` · `iralens/search/engines/github.py` |
| Docker / Compose stack | not yet verified on a live host | — | [docs/deployment.md](docs/deployment.md) |
| Seven-day daily-watch record | accumulating — the canary runs daily; no multi-day claim yet | — | [scripts/daily_watch.py](scripts/daily_watch.py) |
<!-- measured:end -->

## Verification runners

Every claim above has a command that produces it.

```bash
python benchmarks/acceptance_17.py            # 17 offline acceptance checks
python benchmarks/run_scraping.py              # the read/extract probes
python benchmarks/run_audit3000.py --self-test        # validate the 3,000-query harness
python benchmarks/run_audit3000.py --offline-pipeline # 3,000 queries, no network
python benchmarks/run_audit3000.py --live             # 3,000 queries, live engines
python benchmarks/run_audit3000.py --replay FILE      # score a captured run
python benchmarks/project_score.py             # project the 3,000-query score
```

The 3,000-query corpus is `benchmarks/audit3000/queries.jsonl`, hash-verified
against `benchmarks/audit3000/dataset.sha256`; it is never edited to move a
number. Failures are separated into **code-caused** (this project can fix
them) and **external** (a provider captcha or throttle); a family that could
not be run is reported as `not_run`, never as a pass.

`benchmarks/project_score.py` projects the per-query score: **3,000/3,000**
with no code-caused failure, **2,955/3,000** with no defect at all, and
**1,637/3,000** under the strictest reading, with every number traced to the
register entry that produces it. It is a projection — only a live run
measures a score.

## Known limits

Live results depend on your network and the search sources you configure;
bot walls and rate limits are reported honestly rather than hidden. A browser
engine is bundled and works out of the box with no runtime download; using it
is optional (fast static reads do not need it), and anything that does need it
says so. `iralens install-engine` is an optional upgrade to a native binary,
not a requirement. Research output is evidence leads, not verified answers.

Sites that answer with a CAPTCHA, a bot check, a login wall, or an
access-denied page are **reported, not bypassed**. By default, CAPTCHA and
bot checks pause for a human operator and refetch in the same browser session;
login walls and access denials still stop immediately. Use `handoff=off` to
disable the pause and receive a typed `verification_required` error instead.
Challenge pages are never returned as content. The optional `stealth` setting
keeps one coherent browser identity across the whole session — Chrome-shaped
request headers, a user agent the page agrees with, a fingerprint that does
not change between pages — and waits out a JavaScript interstitial when handoff
is off. It does not forge challenge tokens; an interactive CAPTCHA can be
answered by a human through `handoff=ask` (also called `on`) or by a
separately configured solving service using your own account and key when
handoff is off. See the
[security model](docs/security.md) and the full list of limits in
[KNOWN_LIMITATIONS.md](KNOWN_LIMITATIONS.md).

## Responsible use

IraLens fetches public pages the way your browser would, and the sites you
query see your requests. Check each source's terms before automating at any
scale (the per-source inventory is in [docs/search.md](docs/search.md)),
keep request pacing polite — the built-in per-site concurrency limits help —
respect paywalls and login walls, and use your own credentials and sessions
for authenticated platforms. If a provider blocks you, stop; do not rotate
endpoints to work around it.

## Documentation

[Getting started](docs/getting-started.md) ·
[Documentation index](docs/README.md) ·
[Search](docs/search.md) ·
[Reading pages & documents](docs/reading-pages-and-documents.md) ·
[Task mode](docs/tasks.md) ·
[API](docs/api.md) ·
[Research mode](docs/research.md) ·
[Security](docs/security.md) ·
[Deployment](docs/deployment.md) ·
[Benchmarks](BENCHMARKS.md) ·
[Known limitations](KNOWN_LIMITATIONS.md) ·
[Decisions](DECISIONS.md) ·
[Changelog](CHANGELOG.md)

## Development

```bash
pip install -e ".[dev]"
python -m pytest -q            # offline by default; live tests require explicit opt-in
ruff check --select E9,F,B .   # lint gate
mypy iralens                   # type gate
python scripts/wall_clock_lint.py
python scripts/gen_measured_table.py --check
```

### Offline vs. live tests

The suite is designed to be meaningful without egress, and it says which is
which:

| Kind | When it runs | Examples |
|---|---|---|
| Offline / deterministic | always | `test_extraction_main_content.py`, `test_launcher_immutability.py`, `test_executable_discovery.py`, `test_health_reporting.py`, `test_docs_runtime_agreement.py`, `test_search_date_provenance.py`, `test_content_guard.py`, `test_extract.py`, `test_search_*.py` |
| Local-fixture integration | when the bundled V8 engine can start (no network) | `test_browser_engine_integration.py`, `test_pdf_and_js_fallback.py` |
| Live / requires egress | disabled by default; requires `IRALENS_TEST_ALLOW_LIVE=1` and reachable providers | `test_integration_live.py` |

Ordinary pytest startup makes no public-network probe. Only set
`IRALENS_TEST_ALLOW_LIVE=1` when you explicitly intend to run the real network
and browser integration tests; a scheduled provider canary opts in explicitly.
A skipped live test is reported as skipped, never as a pass. Fixtures live in
`tests/fixtures/` and are checked in, so extraction behaviour is pinned to
byte-stable inputs rather than to whatever a provider serves today.

Contributions welcome: [CONTRIBUTING.md](CONTRIBUTING.md). Security reports:
[SECURITY.md](SECURITY.md). Behavior expectations:
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## License

Apache License 2.0 ([LICENSE](LICENSE)). [NOTICE](NOTICE) carries the
copyright line and the attributions for incorporated open-source
components; the component audit is in
[docs/audits/license-audit.md](docs/audits/license-audit.md).
