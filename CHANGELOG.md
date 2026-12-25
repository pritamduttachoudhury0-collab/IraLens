# Changelog

All notable changes to this project are documented here, newest first.

## Unreleased

- Task-first mode above search, exposed through Python, CLI, MCP and HTTP.
  It plans deliverables, asks for missing entities when needed, verifies
  requirements from read passages, recovers through independent routes and
  archives, and reports resumable partial or unverifiable work.
- Search reliability: retain the original query and subject-anchored follow-ups;
  add official technical documentation variants and action evidence; demote
  verified off-topic news; reject weak local-index matches. Repeatedly blocked
  public HTML lanes remain configurable but are not defaults.
- Human verification handoff is on by default (`handoff=ask`; `on` is an alias)
  across Python, CLI, MCP and HTTP. Set `handoff=off` to disable it. A durable
  owner-only store carries public status and a one-use private answer signal;
  the original browser resumes and refetches before reporting success.
- Bounded local DOM screenshot fallback; explicit warnings for inaccessible
  iframe content or images. Screenshots are not pixel-perfect renders.
- Operator-verified read timestamps and handoff diagnostics propagate through
  artifacts, research evidence, provenance and deterministic replay.

## 0.4.0 — 2026-12-15

The shipping release. Three bodies of work, each covered by the offline
suite (**1,187 tests green on Python 3.10–3.13 in CI**, run 49502579768):
the **provider mesh**, the **honesty and platform hardening** ("Green &
Honest"), and the **news retrieval rebuild** with archive and regional
lanes. Live numbers in the README's measured table carry their CI run ids;
targets that were not met say so (the keyless replacement rate is 0.785
against a 0.87 target — measured, not hidden).

### Added — provider mesh (quota-aware multi-provider search)

All lanes are $0. Free-tier keys are optional accelerators, never
requirements; with zero keys configured the engine behaves exactly as
before and the offline gates pass.

- **Provider registry + quota-aware router**
  (`iralens/search/providers/`). Providers declare capabilities (native
  `site:`, date filtering, locale), quota windows and health; the router
  orders the chain per query-shape by capability, circuit health, remaining
  quota and historical success. Reserved lanes (Google PSE) lead only hard
  date+site shapes; free tiers are conserved on easy queries; an exhausted
  lane is dropped with a never-empty fallback chain. Spend lives in
  `~/.iralens/state/provider-quota.json`.
- **Free-tier lanes** behind `iralens configure providers`: Brave
  (~2,000/mo), Tavily (~1,000/mo), Google PSE (~100/day, reserved).
  Unconfigured lanes raise a typed `not_configured` — never a silent skip.
- **Keyless independent indexes** Marginalia and Mwmbl (the Stract lane was
  retired: the service is defunct, verified 2026-12-15 — the adapter stays
  for self-hosted instances).
- **Common Crawl adapter with native `site:`** (url-index `matchType=domain`)
  — one of the two backends with structural domain scoping (with Google
  PSE's `siteSearch`). Capture timestamps are never presented as
  publication dates.
- **Wayback CDX dead-link recovery in the read path (R-4).** A page that
  fails `page_unavailable` may be answered by its archive snapshot —
  always labelled `retrieval_method: "archive:wayback"` with the capture
  timestamp. Rate-limit and captcha walls are **never** archived around,
  and a snapshot that is itself a wall is rejected, not served.
- **Quota spend is visible**: `SearchResponse.providers` diagnostics,
  a `providers` block in `iralens doctor`, and `iralens configure
  providers` — keys are reported set/not-set, never their values.
- **`benchmarks/capture_live.py` + the `Nightly mesh canary` workflow.**
  The capture job records sanitized raw provider responses as the fixtures
  the offline contract tests pin against; the canary measures the mesh
  gate live and annotates the numbers. The redundancy metric counts
  **general indexes only** — verticals and URL indexes cannot inflate it.
  Live measurements and the honest gap analysis are in the README's
  measured table.

### Fixed — honesty and platform hardening

- Every empty answer names a reason; every failure is a typed error.
  Partial benchmark runs report `not_run` per phase instead of passing on
  absent data, and unmeasured claims stay `NOT_MEASURED` with a
  generator-checked measured table.
- Challenge/interstitial detection is context-aware: a wall is a typed
  `captcha` / `rate_limited` refusal, prose alone is not — regression-
  tested against fixture pages, and walls are never routed around.
- Live integration tests refuse to fabricate: without egress they skip
  with a typed reason instead of inventing results.
- Release version agreement is a test, not a convention: packaging,
  runtime, the MCP handshake, the README badge and this changelog must
  agree.

### Changed — platform

- CI matrix is Python 3.10–3.13 with a coverage ratchet (floor 76).
- Wall-clock lint: no live-clock tests against hardcoded dates.
- Default search chain gains the mesh's independent indexes so redundancy
  survives a walled provider (measured: Bing 0.95 and Mwmbl 0.9833 solo
  from CI addresses, where the HTML lanes are captcha'd).

### Added — archive, regional and story-level news

Capabilities adapted from PyNewsBrowser (MIT, (c) 2026 PyNewsBrowser
contributors), ported as native IraLens modules rather than vendored as a
dependency, so they inherit IraLens's SSRF guard, host pacing, typed failures
and cache. Each ported module carries the attribution.

- **Archive lane** (`iralens/search/engines/sitemaps.py`). "climate policy in
  2019", "between 2019 and 2021", "from 2018-03 to 2018-09" and "since
  2018-03-01" now route to publisher sitemaps instead of rolling news indexes.
  Every recent-news source holds a recent window only, which is why historical
  news had no source at all. Bounded crawl (3 publishers, 6 fetches, depth 2,
  5 child indexes, 4 MB cap), `robots.txt`-declared sitemap preferred, 1 s
  per-host pacing.
- **`is_archive` news intent.** A span ending in the current year is not an
  archive question. A bare "history" is not either: "history of the roman
  empire" stays an encyclopedia query, and "latest news on the history of AI"
  stays a news query.
- **Flat freshness for archive queries.** For "in 2019" a 2019 article is the
  correct answer; the 7-day news half-life would have ranked it last.
- **Curated publisher feeds** (`sources_pack.py`, `engines/publisher_feeds.py`).
  22 feeds with region/topic selection, read directly and in parallel across
  distinct hosts (4 per query). This is the lane that reaches Assam and
  Northeast India outlets, which global indexes surface late or never.
- **Story clusters, event timelines and trend signals**
  (`iralens/search/events.py`), exposed as `SearchResponse.events` and
  `SearchResponse.trends` through the API, CLI and MCP. Eight copies of one wire
  report become one story; timelines are ordered by publication dates only and
  state how many stories were excluded; trend scores carry the counts they were
  computed from. All entry points take an injectable `today`.
- **Wider human-verification detection** (`iralens/challenge.py`): the
  "prove you are not a robot" / "verify you are a human" wording family,
  PerimeterX/HUMAN "Press & Hold", DataDome, Kasada, Sucuri and AWS WAF, added
  to the existing reCAPTCHA/hCaptcha/Turnstile/Cloudflare/Imperva coverage.
  Detection and typed reporting only — **no bypass**.
- **Challenge detection on the keyless fetch path** (`fetch_url_text(...,
  detect_challenge=True)`), used by the sitemap, publisher-feed and news-RSS
  lanes. An HTML verification wall becomes a typed `verification_required`
  error instead of being parsed as content. Only HTML is inspected, so a feed
  whose article title mentions a block page is not misread.
- **`contrib/pynewsbrowser/`** — a standalone SSRF fix offered to the upstream
  project, whose `/api/read?url=` and learned URL templates fetched any
  caller-supplied URL with `follow_redirects=True`. Includes the guard, a
  patch, 25 upstream tests and a write-up. Not on IraLens's runtime path.

### Fixed — archive, regional and story-level news

- **Sitemap `lastmod` is no longer promoted to a publication date.** A page
  edited in 2026 is not a page published in 2026. The ported source conflated
  them; the port keeps `publication_date` → `published_at` and `lastmod` →
  `modified_at`, with `date_kind` and a `date_is_revision_only` flag.
- **Sitemap fetch budget now counts attempts, not successes.** Counting only
  successes let a publisher whose sitemaps all fail be walked one request at a
  time through an arbitrarily long index — the bound was decorative.
- **Unreadable sitemaps are a typed failure, not an empty archive.** Previously
  every fetch error was swallowed and the lane returned `[]`, which reads as
  "no historical coverage exists". A readable index whose children all fail is
  now also a failure. A genuinely empty sitemap stays a quiet zero.
- **A verification wall stays typed through the sitemap lane** instead of being
  flattened into a generic outage.
- **Archive domains are deduplicated.** The ported source took `[:3]` of a list
  where one publisher appears twice, spending the domain budget on two
  publishers.
- **Hyphenated URL slugs are tokenized before matching.** `term_set` keeps
  `climate-old-story` as one token, so naive sitemap-URL matching silently
  returned nothing.
- **Story clustering folds English inflections.** "floods displace thousands"
  and "thousands displaced" are one story; "RBI holds rates" and "RBI cuts
  rates" stay separate.
- **`cluster_results(threshold=...)` is honoured.** The parameter was accepted
  and ignored, and the syndication shortcut bypassed it entirely.
- **Containment is no longer reported as exact similarity.** A headline that
  merely contains another no longer scores 1.0.

### Added

- **Recent-news pipeline.** News-shaped queries now route keyless
  news-discovery feeds — Bing News RSS and Google News RSS
  (`iralens/search/engines/news_rss.py`) — alongside GDELT. They carry the
  publisher's own `pubDate` and a direct article URL, which the general SERP
  engines and GDELT's index-seen time do not.
- **News intelligence** (`iralens/search/news.py`): explicit time-window
  detection (today / yesterday / last 24 hours / last 7 days / this month,
  numeric and word forms), wire-timestamp normalization (RFC 822, ISO 8601,
  GDELT compact, epoch), publisher-page publication-date extraction (JSON-LD →
  article meta → `<time datetime>`), bounded source-credibility and
  primary-publisher signals, and cross-domain syndication keys.
- **Four-way date separation.** Publication, updated, index-discovery, and
  retrieval dates are kept apart end to end. An unestablished publication date
  stays `unknown`; it is never substituted with another date. Read artifacts
  now carry `article_dates` metadata, and ranked news results carry
  `date_confidence` and a `news_verification` record.
- **News date/topic verification.** The orchestrator reads the top publisher
  pages (`news_verify_top_n`), corroborates the feed date against the page's
  own metadata, checks topic match, and marks unreadable pages unverified
  rather than presenting them as confirmed fresh.
- **Publication dates from Obscura-rendered pages.** The browser read path now
  extracts publication/modification dates from the *rendered DOM* (JSON-LD,
  meta, `<time>`) via a bounded, read-only JS snippet, using the same priority
  and normalization as the static path. Previously a JS-heavy article rendered
  by the browser lost its date evidence (markdown drops meta/JSON-LD), so it
  could not be date-verified. The date still stays unknown — never invented —
  when the renderer cannot establish it.
- **News-aware ranking.** A dedicated news weight profile (freshness 0.35 on a
  7-day half-life, publisher credibility as its own factor) behind a
  *pure-relevance* gate, so recency never rescues an off-topic result.
- **`SearchResponse.news` diagnostics** and an honest recent-news benchmark
  reporter (`benchmarks/run_recent_news.py`) that reuses the frozen 25-query
  gold predicate and reports blocked runs as blocked — never a fabricated
  score.
- **Regression tests:** `tests/test_recent_news.py`, `tests/test_news_security.py`
  (SSRF via feed/click-wrapper URLs incl. cloud-metadata, injection flagging),
  expanded `tests/test_gdelt.py`, and browser-engine lifecycle concurrency
  tests in `tests/test_engine_lifecycle.py`.
- **`HOW_IT_WORKS.md`** — a plain-English walkthrough for non-programmers.

### Fixed

- **GDELT provider contract.** Pacing corrected from 1 s to the published
  5-second limit; the HTTP-200 plain-text rate-limit notice is now classified
  as `RateLimitedError` (wait) instead of `invalid_json`; a news query with no
  explicit date window gets a gated recency `timespan` (the raw-query and
  explicit-date contracts are unchanged).
- **Browser-engine double-spawn race.** `start()` now serializes
  check-and-spawn-and-handshake under a reentrant lifecycle lock, so concurrent
  callers cannot orphan a second child.
- **Zombie processes.** `close()` and `_terminate()` now `wait()` after
  `kill()`, reaping a child that would not exit instead of leaving a zombie.
- **Test-harness teardown errors.** `tests/conftest.py` restores source
  singletons in the right order relative to pytest's `monkeypatch` undo,
  eliminating two baseline teardown errors under pytest 9. No assertions were
  weakened.

### Changed

- News routing for news-shaped queries is now
  `("bing-news", "google-news", "gdelt")` (was GDELT-only); the corresponding
  routing test asserts the stronger contract.
- Documentation reconciled with the implementation: the stale Mojeek
  "not in default chain" comment, the README bundled-vs-optional browser
  wording, and the recent-news entries in `KNOWN_LIMITATIONS.md` /
  `BENCHMARKS.md` (historical measurements preserved; rebuild noted; live
  validation marked pending).

## 0.3.5 — 2026-10-19

Browser resilience, a working stealth tier, an Obscura provenance and
JS-runtime upgrade, broader keyless search, and honest reporting of optional
features. Live anti-bot effectiveness and real CAPTCHA-solving success remain
**not verified**; the offline contracts and mocked provider outcomes are
covered by the test suite.

### Added

- **Stealth mode now exists.** `stealth: true` (or `--stealth` on the
  engine) turns on a real implementation in the Python/native-V8 tier:
  - **One identity, everywhere.** A new `StealthProfile`
    (`iralens/_internal/browser_engine/stealth.py`) describes a single
    plausible desktop Chrome — user agent, client hints, platform,
    languages, screen, viewport, core count, memory, GPU, canvas seed — and
    is pinned to the engine's storage directory, so the identity does not
    change between pages or between runs.
  - **Browser-shaped requests.** A new transport
    (`iralens/_internal/browser_engine/transport.py`) speaks HTTP/1.1 the
    way Chrome does: one reused connection per origin, the header set and
    order Chrome sends (`sec-ch-ua*`, `Upgrade-Insecure-Requests`,
    `Sec-Fetch-*`, `Priority`, …), `Accept-Encoding` advertising only the
    codecs this process can decode, and transparent gzip/deflate/brotli/zstd
    decoding. `urllib` is gone from the request path: it forces
    `Connection: close`, replaces `Accept-Encoding` with `identity`, and
    cannot keep a connection alive.
  - **A page that agrees with its headers.** `stealth.js` runs before the
    page's own scripts and pins what the upstream engine otherwise
    re-randomizes on every navigation (screen, viewport, core count,
    memory, canvas), syncs the user agent and client hints with the
    headers, denies geolocation the way a browser without the permission
    does, hides the engine's own host globals from reflection APIs, and
    supplies a 2D canvas where there was none (`getContext("2d")` used to
    return `null`).
  - **Challenge handling.** A JavaScript interstitial is waited out (the
    page's own script sets a clearance cookie; the engine waits for it and
    refetches). An interactive CAPTCHA is handed to a solving service the
    operator configured with their own API key (`captcha_provider` +
    `captcha_api_key`), and the answer is entered into the page the way a
    browser would. With no service configured, a challenge is reported, not
    bypassed.
  - **Optional TLS impersonation.** `pip install "iralens[stealth]"` adds
    `curl_cffi`, which reproduces Chrome's TLS and HTTP/2 fingerprints for
    `https://` requests. Without it the capability is reported as
    unavailable rather than assumed.
- **The browser tier now stops at a verification page.** A CAPTCHA, a
  bot-check interstitial, a login wall, or an access block served to the
  browser raises a typed `verification_required` error instead of being
  returned to the agent as content. This closes the same hole the static
  reader closed earlier, and the navigation result carries a `challenge`
  block saying what was met and what was done about it.
- **The engine's capability report grew.** `tls_impersonation` and
  `captcha_solver` are now reported with their real availability, and the
  `stealth` entry distinguishes *requested*, *supported* and *applied*.
- **Obscura provenance corrected and JS runtime upgraded.** The vendored
  revision `bd9529418b7fa975b50eabeac415cfaaa865a588` is the upstream
  `v0.2.5` tag commit, not a post-`v0.2.4` snapshot; the engine version,
  prebuilt-binary version and provenance docs now say so. Two post-`v0.2.5`
  upstream `bootstrap.js` fixes were adopted as documented local patches:
  same-document fragment navigation (with an IraLens host bridge delivering
  `hashchange` in the Python/native-V8 tier) and real
  `HTMLOListElement`/`HTMLLIElement` identity. The WebCrypto AES-KW work was
  reviewed and rejected for this release because it requires native ops the
  vendored Rust tree and host bridge do not provide. See
  `iralens/_internal/browser_engine/UPSTREAM_PROVENANCE.md`.

### Search — keyless coverage iteration

- The first external all-200 datacenter search run on `240ff01` measured a
  71.5% keyless gold-hit rate (143/200), with no paid-backup calls. This is
  below the requested 90%; recent-news was 0/25 and non-English 12/25.
  DuckDuckGo was circuit-open throughout and Bing intermittently so; this is a
  single network-dependent measurement, not a causal A/B or universal rate.
- Added intent-routed GDELT DOC 2.0 news search as a public, keyless
  current-event index. Its index-seen timestamp is retained as provenance and
  is not mislabeled as article publication time. Live reachability and quality
  remain to be measured.
- Expanded local-language routing with conservative Latin-script language
  hints, Japanese kana precedence, and Ukrainian/Persian script distinctions.
  These hints steer Wikimedia/Bing queries but are not a general language-ID
  model.
- Promoted Mojeek to a tertiary default fallback after DuckDuckGo and Bing;
  requests are capped at eight seconds and continue through the shared circuit
  breaker. Its live parser and terms still need network verification.
- Added intent-routed Crossref, arXiv, Stack Exchange, and GitHub public-API
  adapters. They are specialist sources, not general indexes, and make no
  live-availability or 90% quality claim.
- Reformulation now sends the full query first and stops after adequate
  coverage/result count; focus, jurisdiction, and decomposed forms are tried
  only when the initial set is weak or short. The request plan prioritizes
  those focused forms over generic keyword rewrites.
- Coverage matching now uses token boundaries, including separately tokenized
  URL host labels, so substrings such as `kit` in `ticket` cannot count as an
  answer-bearing match.
- Paid backup attempts are deferred until keyless query forms finish. The
  opt-in `search_paid_fallback_on_low_coverage` setting allows one paid call
  only when the keyless-only coverage verdict is `low`; the response reports
  the trigger and pre-fallback verdict.
- The frozen reliability runner reports a conservative `free_replacement_rate`
  (gold top-5 hit with no paid-backup attempt) and a paid-backup query rate.
  Neither is gated or claimed as a 90% result until a live labeled run exists.

### Fixed

- **A verification page could be returned as research content.** A CAPTCHA
  widget, bot-check interstitial, login wall, or access-denied page that
  rendered cleanly passed every downstream check as a successful read, so
  "verify you are human" could reach the agent as evidence. New
  `iralens/challenge.py` classifies these on both the raw response body and
  the extracted text; the web source raises a typed
  `VerificationRequiredError` (a subclass of `PageUnavailableError`, so
  existing handlers are unaffected). A challenge no longer escalates to the
  browser tier — the previous code actively recommended retrying one through
  a full browser render, which cannot succeed.
- **`--stealth` was a phantom flag.** It was declared on the engine CLI,
  forwarded to the subprocess, parsed by argparse, and then never read. An
  operator setting `stealth: true` had no way to know nothing had changed.
  The engine now advertises what it actually implements in the MCP
  `initialize` response (`requested` / `supported` / `applied`), and a
  requested-but-unavailable feature is reported on stderr and in `doctor`
  rather than being silently dropped. It warns rather than fails: taking the
  browser tier down over an optional cosmetic flag would be worse than
  continuing without it.
- **Proxy credentials were exposed on the process command line.** The proxy
  URL was passed as `["--proxy", str(proxy)]`. `/proc/<pid>/cmdline` is
  world-readable, so a proxy URL of the common form
  `http://user:pass@host:8080` published its password to every account on
  the machine. The proxy now reaches the engine through its environment
  (`IRALENS_ENGINE_PROXY`), which is owner-readable only. An explicit
  `--proxy` flag still works and still wins over the environment.

### Fixed (retrieval trust — IraPulse gap analysis)

- **F-02 — silent fusion degradation.** An open circuit did not reduce the
  result count, because another engine filled the slots, so a caller saw a
  healthy-looking top 5 assembled by a substitute (typically an
  entity-matching index). Every result now carries a `degradation` block
  derived from engine outcomes, including on the legacy `search()` path.
- **F-03 — freshness rescued irrelevant results.** A page published today
  scores ~0.98 on freshness, so dated junk outranked undated relevance.
  Relevance is now gated; below the floor, freshness is held at neutral.
- **F-05 — snippets were chosen by length**, which prefers verbose
  boilerplate over the passage carrying the answer. Selection now scores
  term coverage and density, penalises marketing copy, and credits a figure
  when the question asks for one.
- **F-08 — `doctor` reported `ok` during a partial outage.** Health now
  reads breaker state (a local read; doctor stays non-destructive) and
  reports `warn` with the tripped engines named.
- **F-09 — disagreements were never surfaced.** Figures sharing a unit that
  differ by more than 5% across distinct domains now produce a conflict
  record retaining both sides with sources and dates, plus a `sufficiency`
  label (`insufficient` / `undated` / `sourced`). Detection is lexical and
  heuristic and never adjudicates which source is right.
- **F-06 and F-07** (extraction flattening; injection false positive on
  benign documentation) were fixed in 0.3.1; the audit was run against
  `main` before that remediation, which is recorded in `KNOWN_LIMITATIONS.md`.
- **F-10** — README test count and cache-TTL documentation brought back in
  line with the code.

### Security

- Browser **subresource** SSRF now has regression coverage: a hostile page
  naming an internal host in a `<script src>` is refused and recorded as
  `blocked_subresource` while the rest of the page still renders. The
  control itself already worked; only the test was missing.
- No security control was weakened to make anything pass: no timeout raised,
  no assertion relaxed, no test skipped, no validation bypassed.

### Still open

- **F-01 — concept-level retrieval** for generic and multi-concept queries
  is **not** fixed and is **not** claimed to be fixed. It requires live
  queries against search providers to measure, which this offline
  environment cannot do. See `KNOWN_LIMITATIONS.md`.
- **F-11 — the 12,000-query paired benchmark** has still not been run
  (0 queries submitted). The ≥98% bar remains untested.

### Documentation

- `KNOWN_LIMITATIONS.md`: verification pages are reported by default and are
  solved only through an operator-configured provider; challenge detection is
  conservative; stealth is an identity-consistency tier whose limits and
  optional dependencies are stated explicitly.
- `docs/security.md`: browser navigation guard, verification-stop control,
  proxy and solver credentials moved to the environment, and known gaps.
- `README.md` and `docs/getting-started.md`: how to enable stealth, install
  the optional `iralens[stealth]` TLS backend, and configure a solver with
  the operator's own credentials.
- `docs/reports/BROWSER_RESILIENCE_IMPLEMENTATION_REPORT.md`: implementation report
  separating verified facts from inferred conclusions and untested
  assumptions; `docs/OBSCURA_UPGRADE_REPORT.md` records the upstream audit.

## 0.3.1 — 2026-10-18

Remediation of the eight findings from the feasibility-gated partial audit of
2026-10-18 (`F-01`…`F-08`), plus the defects found while reproducing them.
Every fix is covered by a deterministic offline regression test; nothing in
this release requires network access to verify.

### Fixed

- **F-01 — main-content extraction flattened pages and contaminated the
  title.** `select_main_content()` returned *markdown*, which
  `html_to_markdown()` then re-parsed as HTML; with no block tags left to
  break on, a whole page collapsed into one line and the artifact title
  (taken from the first heading line) became the entire body. The selector
  now returns an HTML fragment (`_ContentSerializer`) and the document is
  converted exactly once. Titles come from `<title>`/`<h1>` metadata, are
  bounded to 200 characters, and the content budget applies to content only.
  `metadata.total_chars` is now reported even when nothing was truncated.
- **F-02 — setup and doctor rewrote a tracked launcher with machine
  absolute paths.** `ensure_bundled_launcher()` wrote the running
  interpreter's path into `iralens/_internal/browser_engine/bin/`, dirtying
  every checkout. The in-package launcher is now relocatable, path-free
  package data that is only ever read; the machine-local launcher is
  generated into the writable per-user engine cache instead. An unrefreshable
  target reports unavailable rather than returning a stale path.
- **F-03 — `doctor` reported an installed yt-dlp as "not installed."**
  Discovery used `shutil.which()` alone, so a tool installed in the running
  interpreter's environment was invisible when that environment was not on
  `PATH`. `proc.resolve_executable()` now also checks the interpreter's own
  `bin`/`Scripts` directories and a `python -m` module fallback, and
  `scripts/setup.sh`/`setup.ps1` put the venv on `PATH` for the health check.
- **F-04 — search health over-claimed.** `SearchSource.health()` special-cased
  only the browser status `off`; `error` fell through to an `ok` message
  claiming a rendered fallback, and the message implied upstream providers
  had been probed. Health now returns structured `details`
  (`direct_search`, `browser_fallback`, `provider_probe`) and a browser
  `error` yields `warn`, never `ok`.
- **F-05 — search-cache TTL documentation was stale.** `docs/search.md` said
  900 s; the configured default is 300 s. The documentation is corrected and
  a test ties the documented number to `Settings`.
- **F-06 — stale RSS security claim.** `docs/security.md` and
  `KNOWN_LIMITATIONS.md` said RSS uses its own HTTP client and does not pin
  DNS answers; `sources/rss.py` uses `safe_urlopen`. The documents now name
  the source that actually still uses `requests` (`transcribe`).
- **F-07 — benign documentation triggered the tool-directive flag.** The
  `tool_directive` pattern matched the bare phrase "run function", so the
  Python asyncio page was flagged. The rule now requires syntactic evidence
  of an invocation (a shell, a named target, or an imperative aimed at the
  reader). Explicit injections are still flagged; flags remain advisory.
- **F-08 — legacy artifacts lost date provenance.** `to_artifacts()` dropped
  `date_evidence`, `date_kind` and `modified_at`. All three are now carried
  in both `metadata` and `provenance`, so every non-null date that affects
  freshness is traceable.

### Added

- `tests/fixtures/extraction/` — eight deterministic HTML fixtures covering a
  qualifying `<main>`/`<article>`, headings, paragraphs, both list kinds,
  links, tables, Unicode, nested containers, malformed HTML, script/style
  exclusion, missing and over-long titles, and the selection threshold.
- Five new offline test modules: `test_extraction_main_content.py`,
  `test_launcher_immutability.py`, `test_executable_discovery.py`,
  `test_health_reporting.py`, `test_docs_runtime_agreement.py`, plus
  `test_search_date_provenance.py` and an expanded `test_content_guard.py`.

### Changed

- `SourceHealth` gained an optional structured `details` mapping, carried
  through `to_dict()` and therefore through `doctor`. Additive: existing
  consumers see the same fields as before.
- The browser-engine subsystem keeps its own independent version (`0.2.4`).

### Notes and limitations

- The 12,000-query paired benchmark referenced by the audit was **not**
  executed. It remains unstarted: no query manifest was produced and no
  per-query criteria were registered. Offline tests do not substitute for it.
- F-08's suspect `published_at: 2015-03-13` on a Python 3.13 page is
  **unresolved**. The raw engine response was never captured, so no cause is
  assigned; the date is now inspectable and typed `unknown` rather than
  asserted as a verified publication date.
- Live provider reachability, DNS-rebinding, redirect-to-private and
  scanned-PDF OCR paths were not exercised in this environment.

## 0.3.0 — 2026-10-18

Remediation of the independent audit of 2026-10-17, in three phases, plus a
fourth pass over the audit's own corpus. The complete error register
(E-01…E-45, the cross-audit ID map and the phase plan) is in
`docs/audit/ERROR_REGISTER.md`.

### Phase A — Integrity & Truthfulness (E-01…E-13)

The system no longer reports things that did not happen: a typed
`RateLimitedError` instead of a mislabeled reader failure, a shared
mode-aware HTTP classifier, cache provenance that is threaded explicitly
instead of inherited from the previous page, `srprop=snippet` so Wikipedia
hits carry context, revision timestamps reported as `modified_at` instead of
as publication dates, a scrubbed and bounded `detail` in `to_dict()`, a
structural block classifier, a truncation notice inside the character
budget, atomic and private session state, and a central content scan on
every artifact that leaves the facade.

### Phase B — Completeness & Scale (E-14…E-27)

The `site:` operator survives tokenizing and reformulation and is enforced on
the results; pagination is real (`offset`, Bing `first`, DuckDuckGo/Mojeek
`s`, SearXNG `pageno`, Wikipedia `sroffset`); Reddit can list a subreddit
through the anonymous RSS transport; a first-class Indie Hackers source
replaces the dead `/groups` and topic routes; date filters can exclude
undated results; a process-wide per-host rate budget paces requests and
honours `Retry-After`; every search carries an answer-coverage verdict; an
engine whose optional prerequisite is missing is reported as *not
configured* rather than as a failure; provenance is the recorded `found_via`,
not the stale `last_query`; post metadata is typed (`PostRecord`);
de-duplication works across a sweep; RSS permalinks are canonical.

### Phase C — Extraction, Resilience, Safety & Test-Readiness (E-28…E-35)

Application shells are detected structurally (link density, sentence
density, menu blocks) instead of by length alone; the extractor selects the
page's main-content region; the vendored browser's rendered-text collector
no longer leaks script or style source and tolerates attribute access on a
non-element node; the reader remembers a renderer that is dead for a host;
reads report the effective URL and the redirect chain, and preserve the
query string; the three acceptance harnesses are in the repository; and the
documentation matches the measured behaviour.

### Post-phase — retrieval quality: the `site:` path, the coverage metric, and the query form (E-36…E-38)

Three defects found by going back to the live providers rather than to the
captured baseline.

- **E-36 — the `site:` operator lost its path.** `site:github.com/scipy/scipy`
  was parsed as `site:github.com`, so a repository query became a whole-site
  search and the scope gate accepted any page on the host. The path is now
  parsed, enforced against the result URL, and survives tokenizing and
  reformulation. 324 of the 3,000 corpus queries (10.8%) carry a path scope.
- **E-37 — the answer-coverage metric judged the whole question.** A result
  was scored as failing to cover a question about a primary source when it
  did not contain the word "primary", and a page titled "GLOBLE" "covered" a
  question about global temperature on one long word. The metric now judges
  the question's *subject* — the request shape removed — and its
  *distinguishing* terms. Against ten hand-labelled real provider captures
  the old metric agreed with the human judgement in 6 of 10 and the new one
  in 10 of 10.
- **E-38 — only one query form was ever sent.** A long research question
  with a request shape is answered by a loose engine with its head term:
  "Welcome to Python.org" for a question about `asyncio.TaskGroup`, the
  nginx home page for a websocket question. A new `focus` reformulation
  strategy sends the question's subject on its own, **in addition to** the
  full question — the audit's "keep the full query; do not silently
  simplify it" is honoured literally. Measured on the loose engine, the
  on-target rate for "nginx reverse proxy websocket version specific known
  issue" goes from 0/10 to 7/7.

Two consequences followed from the same investigation. A *short* keyword
form is a liability — the two-word form of "What is the capital of Assam?" is
"capital assam", which returns 0 on-target results where the question
returns 10 — so keyword forms are only sent when they still carry at least
three content terms. And the audit's 45 manual relevance labels cannot be
used as ground truth: 17 of them are Wikipedia results whose title matches
the question's subject but whose snippet was empty before E-03, so the
reviewer was judging a page they could not see.

The subject split that `focus` depends on is measured, not asserted: the
corpus records the topic of every templated query, and the splitter
recovers **2,622 of 2,950 = 88.88%** of them exactly
(`benchmarks/measure_focus_split.py`). The request lexicon is derived from a
training half of the corpus and scored on a held-out half: **89.15%**
(`benchmarks/derive_request_markers.py`).

### Post-phase — four more defects, found in the corpus itself (E-39…E-42)

The audit bundle was rebuilt from the uploaded documents
(`benchmarks/extract_audit_bundle.py` recovers all 101 embedded files) and
every corpus query was re-examined against the result it actually received.

- **E-39 — a query that names a page was searched for, not read.** 130 of
  the 3,000 queries (4.3%) are a URL, sometimes followed by what the caller
  wants from that page. The engine tokenized the URL into words and searched
  for them, so `https://docs.python.org/3/` was answered with the Wikipedia
  article *HTTPS* and `https://react.dev/learn` with the article *Svelte*.
  A URL at the head of a query is now a **read** request: the page is
  fetched through the normal reader and returned, with its own text as the
  answer. A URL followed by a question, and a query naming two pages, are
  still searches. On the 9 of the 130 URLs the sandbox can reach, the
  coverage verdict went from `low` to `good` in 9 of 9 cases. Of the
  baseline's 1,620 low-coverage queries, 124 are URL queries, so the read
  path addresses 7.7% of that set directly.
- **E-40 — the request shape named a kind of source and the ranking ignored
  it.** "official documentation", "primary literature", "government
  guideline" say what kind of page would answer the question. The ranking
  now reads that and gives a page of the requested kind a bounded, additive
  bonus of 0.20 of the relevance scale — additive, so the kind of a page
  can never outrank a page that simply answers the question, and a bare
  homepage is never boosted. Calibrated against the captured set
  (`benchmarks/measure_shape_ranking.py --sweep`): at the shipped 0.20 the
  top result changes in 32 of the 1,250 questions that ask for a kind of
  source, 5 of them for the better and 3 for the worse.
- **E-41 — the backward scan for a request word fell through when it found
  none**, inventing a request shape out of whatever trailed ("… arXiv
  1706.03762" became the shape "1706.03762"). The corpus's topics are now
  recovered exactly in 2,622 of 2,950 (88.88%), up from 88.78%.
- **E-43 — a bare year in the request lexicon was hiding the request
  shape.** The learned phrase set contained "2026", and the high-precision
  matcher takes the longest known phrase at the end of a query, so every
  query ending in a year was split *at the year*: "India GDP official
  dataset download October 2026" became the shape "2026", which says
  nothing about the kind of source wanted. A year is a temporal qualifier,
  not a request: it is separable on its own, but it never shadows the
  request before it. Every templated query in the corpus now gets a shape
  (0 of 2,519 without one), and the questions that ask for a kind of source
  rise from 1,159 to 1,250. The corpus's topics are still recovered in
  2,622 of 2,950 (88.88%) and the lexicon still scores 89.15% held-out.
- **E-42 — the GitHub adapter answered a repository sub-page with the
  repository.** Its regex matched `github.com/<owner>/<repo>` anywhere in a
  URL, so `https://github.com/astral-sh/uv/issues` was read as the
  repository's README. A sub-page now falls through to the generic web
  reader, as the adapter's own error message always claimed.

### Post-phase — a defect in our own measurement (M-01)

Projecting the score exposed a fault in the harness this project wrote to
measure the audit. The `RL` predicate used a lexical term-overlap proxy and
charged every low-coverage query to the code; against the audit's own 45
manual relevance confirmations that proxy has precision 0.016 and recall
0.756. The audit's own S-RL entry says `root_status: "Unknown"` and names
only the *reporting* as ours. The family is now split: `RL` (the response
hid the low coverage → `code`, fixed by E-22) and `RLR` (the results are
weak → `unresolved`, not attributable). A post-fix run now reaches a
code-caused count of zero instead of sticking at 2,098. Pinned by
`tests/test_audit_attribution.py`.

`benchmarks/project_score.py` is the new projection tool: it replays the
audit's captured baseline, applies the documented fix semantics of each
register entry, and reports the per-query outcome with every number traced
to the entry that produces it. It reports **3,000/3,000** with no
code-caused failure, **2,955/3,000** with no defect at all, and **1,637/3,000**
under the strictest reading. It is a projection, not a measurement.

### Measured

- `pytest -q` — **644 passed, 14 skipped, 0 failed**.
- `ruff check --select E9,F,B .` — clean. `mypy iralens` — clean.
- `python benchmarks/acceptance_17.py` — **17/17**.
- `python benchmarks/run_scraping.py` — **12/12**.
- `python benchmarks/run_audit3000.py --offline-pipeline` — **14,262/14,262
  clean** over the frozen 3,000-query corpus.
- `python benchmarks/run_audit3000.py --replay <audit baseline>` — 31,264
  checks: **8,435 code-caused**, **5,223 external**, 17,606 clean.
- `python benchmarks/project_score.py` — **3,000/3,000** with no code-caused
  failure; **2,955/3,000** with no defect at all; **1,637/3,000** strict.
- `python benchmarks/measure_focus_split.py` — the subject split recovers
  **2,622 / 2,950 = 88.88%** of the corpus topics exactly.
- `python benchmarks/derive_request_markers.py` — the request lexicon, learned
  on a training half of the corpus, scores **89.15%** on the held-out half.
- `python benchmarks/measure_shape_ranking.py --top1` — the audit's own
  captured results, ordered by the old code and by the current code: the
  top result differs for **59 of 2,743** queries. The coverage verdict
  calls 6 of them better and 11 worse, and every one of those 11 replaces
  a portal homepage with a specific page about the subject — the verdict
  rewards a page that repeats the question's words, not one that answers
  it, so no net improvement is claimed from that number.
- `python benchmarks/measure_url_reads.py` — the corpus's 130 URL-anchored
  queries, asked again: **9 of the 9** that this machine can reach go from
  coverage `low` to `good`; the other 121 are blocked by the sandbox's
  egress policy.
- `python benchmarks/measure_shape_ranking.py --sweep` — the request-shape
  preference, swept against the captured 3,000-query set: at the shipped
  bonus of 0.20 the top result changes in 32 of the 1,250 questions that
  ask for a kind of source, 5 of them for the better and 3 for the worse.
- `python benchmarks/ab_query_forms.py` — over ten hand-labelled real
  provider captures: the `focus` form is **7/7** on-target where the loose
  engine returns **0/10** for the full question; the coverage metric agrees
  with the human labels in **10/10** captures (6/10 before E-37).
- The live 3,000-query run is **not measured** in the verification
  environment: it can reach package indexes and GitHub only, so the
  provider-side captchas and throttles could not be exercised. The runner
  reports `not_run` with the reason.

### Part 1e — one defect found by the release's own CI (E-44)

- **E-44 — a test replaced a shared object's engine in place.** The source
  registry keeps one instance per source, so the E-26 de-duplication test
  installed a fake search engine on the shared `web-search` source and the
  assignment outlived the test. A later *live* test then ran against the
  fake, "found" `https://a.example/shared` and failed trying to open it.
  The suite passed locally only because the live tests skip without a
  network; GitHub's runners have one, so CI is where it showed
  (1 failed, 650 passed). The test now uses `monkeypatch.setattr`, and an
  autouse fixture snapshots the whole source registry around every test so
  that no test can leave a shared object changed.

### Part 1e, continued — a second defect the release's CI found (E-45)

- **E-45 — a rate-limited GitHub API was reported as an authentication
  problem.** The adapter mapped every 401 and 403 to `AuthRequiredError`.
  GitHub answers an exhausted anonymous quota with 403 and a body that says
  "rate limit exceeded", and answers a forbidden resource with 403 and a
  different body; the two need different answers (*wait* versus
  *authenticate*). The release's own CI hit exactly this: the runner's
  shared address exhausted the anonymous quota and the live GitHub tests
  failed with an error pointing at the wrong thing. The adapter now raises
  the typed `RateLimitedError` for a rate limit, and the live tests follow
  the project's own rule — a check the provider refuses is *unverified*,
  not failed and not passed.

### Release engineering

- The release is **0.3.0** and the version is written in four places —
  `pyproject.toml`, `iralens/__init__.py`, the MCP `clientInfo` handshake
  and the README badge. A test asserts that all four agree
  (`tests/test_release.py::test_the_version_is_the_same_everywhere_it_is_written`),
  so a badge that lies about the build cannot be shipped.
- The sdist and the wheel are built with `python -m build`, checked with
  `twine check` (both **PASSED**), checksummed (`dist/SHA256SUMS`) and
  attached to the GitHub release. Both were installed into a clean virtual
  environment and reported `iralens 0.3.0`.
- `.github/workflows/release.yml` builds the sdist and the wheel from the
  tagged commit, checks them with `twine`, and attaches them (with their
  `SHA256SUMS`) to the release — the artifacts are built where they are
  uploaded, not copied from a workstation.
- `.github/workflows/publish.yml` publishes to PyPI with **trusted
  publishing** (a GitHub OIDC token exchanged for a short-lived PyPI upload
  token). No API token is stored in the repository; the one owner-side step
  is in `docs/releasing.md`.
- The newest merged code is installable without a clone:
  `pip install "iralens @ git+https://github.com/pritamduttachoudhury0-collab/IraLens.git"`.
  The README, the getting-started guide and the known-limitations list now
  say so, and no longer say the package "is not yet published to PyPI"
  without saying what to do instead.

## 0.2.1 — 2026-10-16

The cleanup release: one polished repository, product-language docs, and a
fully verified feature walk. No feature was removed; one routing bug found
during final verification was fixed.

### Fixed

- The CI workflow file is now valid YAML (an unquoted step name had made it
  unloadable, so the gate had never executed); CI passes on Python 3.10 and
  3.12.
- `open()` / `POST /v1/read` now fall back to the generic web reader for
  github.com URLs that are not `/<owner>/<repo>` (the GitHub source reports
  the shape as `OperationUnsupportedError` instead of a generic extraction
  failure, which `open()` treats as fall-through). Regression test added.

### Changed (structure and docs)

- Audit evidence moved to `docs/audits/`: license audit, 2026-10-09
  production acceptance audit, 2026-10-14 paid-search replacement audit,
  page-read failure triage, and the final verification report.
- Consolidated the documentation set with an index (`docs/README.md`):
  getting-started, search (absorbs the reliability and source-policy
  guides), reading-pages-and-documents, research, api, security, deployment.
- Rewrote `README.md` (measured-results table limited to dated, evidenced
  numbers; everything else labeled not yet verified), `DECISIONS.md` (design
  notes without process language), `KNOWN_LIMITATIONS.md`,
  `ARCHITECTURE.md`, and `BENCHMARKS.md`.
- Added `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`,
  `.editorconfig`, and GitHub issue/pull-request templates.
- Version is consistent at `0.2.1` in packaging, runtime, MCP handshake, and
  badges. (Tagged `v0.2.1`, not `v0.1.0`, because `v0.2.0` was already
  released and re-tagging a lower version would rewind the line.)

### Removed

- `results/2026-10-16/REPORT.md` — byte-identical duplicate of the
  2026-10-14 audit report (the surviving copy is in `docs/audits/`).
- `tools/install_engine.py` — thin duplicate of the packaged
  `iralens install-engine` command.
- `docs/PHASE_STATUS.md`, `docs/CAPABILITY_MAP.md` — process-tracking
  documents; their verified numbers live in the README measured table and
  `docs/getting-started.md`'s capability status.
- `AGENTS.md` — its durable rules moved into `CONTRIBUTING.md`.

### Housekeeping notes (release process)

- Merged the one working branch that still had unmerged work (cleanup
  verification notes); all other working branches were already part of
  `main`. The former paid-search audit branch no longer exists on GitHub;
  its report is the document in `docs/audits/`.
- Pre-cleanup safety point: annotated tag `archive/pre-cleanup` on the
  pre-cleanup `main` tip (a fixed-branch session cannot push a branch, so a
  tag serves as the recovery point).
- Changes reach `main` through a normal pull-request merge; history is
  untouched.
- Manual dispatch of `daily-watch.yml` was refused by the automation token
  (HTTP 403); the script itself was verified locally (2/2 live reads) and
  the schedule stands. Editing repository metadata (topics, description)
  was refused the same way; the existing repository description is kept and
  topics can be added in the repo settings.
- Release tagged `v0.2.1` on the merged `main`; the eight now-merged working
  branches were deleted only after the `archive/pre-cleanup` tag was
  confirmed on GitHub.

### Verification (full record: `docs/audits/final-verification.md`)

- Clean-environment install from the README: pass.
- Tests: **429 passed, 14 skipped, 0 failed** (skips are live-network and
  browser-engine tests, each with a stated reason); ruff (CI selection)
  clean; mypy clean across 67 source files.
- Feature walk: 23/23 runnable checks pass, including live GitHub reads,
  GitHub search, MCP (49 tools, three calls), the HTTP API with the
  paid-style swap, research over live GitHub content, PDF extraction,
  health memory, caching, and the daily-watch script (2/2).
- Honestly unverified here and labeled as such: live search-engine
  production (last measured 2026-10-14: DuckDuckGo 15/15, Bing 15/15), the
  frozen live benchmark, OCR execution, browser-engine execution, Docker,
  Windows setup, paid-provider parity, seven-day watch record.

## Unreleased (pre-cleanup record, 2026-10-16)

- Baseline recorded before the cleanup: 428 passed, 14 skipped; mypy clean
  on 67 files; ruff CI selection (E9,F,B) clean.
