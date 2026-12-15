# Search

How IraLens finds things on the web: engines, filters, ranking, reliability,
caching, and the source policy you should review before deployment.

## Three ways to call it

```bash
# 1. Simple: ranked artifacts
iralens search "solar cell efficiency" --limit 5

# 2. Structured: filters, engine choice, provenance
iralens search-api "solar cell efficiency" --limit 5 \
    --date-from 2024-01-01 --include-domain nrel.gov --file-type pdf \
    --engine duckduckgo --engine bing --cache use
```

```python
from iralens import IraLens
with IraLens() as lens:
    artifacts = lens.search("solar cell efficiency", limit=5)            # List[Artifact]
    resp = lens.search_api(
        "solar cell efficiency",
        filters={"date_from": "2024-01-01", "include_domains": ["nrel.gov"]},
        options={"max_results": 5, "engines": ["duckduckgo", "bing"], "cache": "use"},
    )
    for r in resp.results:
        print(r.score, r.url, r.engines, r.score_breakdown, r.security_flags)
    print(resp.outcomes, resp.fallbacks, resp.filters["report"], resp.cache)
```

MCP: the `search_api` tool takes `query`, `filters`, and `options` objects
with the same keys.

## Engines and the default chain

The configured general chain is `duckduckgo -> bing -> mojeek -> wikipedia -> semantic-search`:

- **duckduckgo** and **bing** fetch public results pages over direct HTTP
  (no key needed). Bing is experimental.
- **mojeek** is a tertiary, keyless fallback after DuckDuckGo and Bing. It is
  normally reached only when an earlier engine fails or the configured
  independent-engine target has not been met. Its live HTML behavior is still
  network-dependent; the request has an 8-second cap and the shared circuit
  breaker applies.
- **wikipedia** uses Wikimedia's official API with an identifying User-Agent
  and at least one second between requests. It tries a detected language
  edition first, then English if no local-edition hits are found. Detection
  uses Unicode script plus conservative lexical hints for common Latin-script
  languages; it is still a heuristic. Wikipedia is supplemental, not general
  web search; for procedural/statistical/current queries the ranker caps it at
  one result.
- **semantic-search** is the optional `mcporter`/Exa bridge, used only when
  installed.
- On current-event/news-shaped queries, **GDELT DOC 2.0** is routed before
  the general chain. It is a public, no-key news index that returns direct
  publisher URLs. Its `seendate` is only an index-seen timestamp, never
  represented as an article publication date. GDELT's live availability and
  relevance are network-dependent and must be measured on the operator's
  network.
- Other intent-routed public APIs complement the general chain: Crossref +
  arXiv for scholarly papers, Stack Exchange for software questions, and
  GitHub's REST API for repository, issue, or release lookups. These are
  specialist indexes, not general web search. They need no key for public data
  (GitHub can use an operator-supplied `IRALENS_GITHUB_TOKEN` for its higher
  authenticated quota). API terms and rate limits apply. Disable specialist
  routing with `IRALENS_SEARCH_SPECIALIST_ENGINES=false`, or select
  `options.engines` explicitly to own routing for one request.
- A configured **private SearXNG** instance is inserted before Bing, and the
  optional **paid-backup** (Brave, Serper, or Tavily) is appended only when
  both its provider and key are configured. No third-party public SearXNG
  host is queried by default.

Query reformulation is **adaptive** by default: IraLens sends the full query
first, then tries the next focus/jurisdiction/sub-question form only if the
result set is low/partial coverage or too short. This saves provider calls
when the first SERP already answers the question. Set
`IRALENS_SEARCH_ADAPTIVE_QUERIES=false` to restore eager execution of every
configured reformulation.

The paid backup remains opt-in. By default it runs only when the keyless
engine chain cannot meet its configured redundancy target. If a paid key is
configured, the operator can additionally set
`IRALENS_SEARCH_PAID_FALLBACK_ON_LOW_COVERAGE=true`; after all keyless query
forms, IraLens then makes **one** paid call only when coverage is `low` (not
merely when the free sources are partial). The response's `paid_fallback`
block reports whether a paid call was attempted, its trigger, and the
keyless-only coverage verdict. Nothing is sent to a paid provider unless its
provider and key are configured.

The reliability benchmark requires **two engines to succeed on 80%+ of
queries on their own**, so a single endpoint cannot be the whole system. A
self-hosted SearXNG removes dependence on a shared public instance but still
forwards queries to whichever upstream engines its operator enables (see the
source policy below).

```bash
export SEARXNG_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
cd deploy/searxng && docker compose up -d      # see deploy/searxng/README.md
export IRALENS_SEARXNG_INSTANCES="http://127.0.0.1:8888"
export IRALENS_ALLOWED_PRIVATE_HOSTS="127.0.0.1:8888"
```

`IRALENS_ALLOWED_PRIVATE_HOSTS` is an exact `host` / `host:port` allowlist
consulted **only by search transports**. Page reads stay strict, so a
private URL that appears in a search result is still blocked; link-local and
metadata names are refused even when allowlisted.

## News and archive lanes

News-shaped and archive-shaped queries are routed to additional keyless lanes
*before* the general chain. The general engines still run alongside them, so a
news answer never depends on one provider.

| Lane | Name | What it returns | Why it exists |
|---|---|---|---|
| Bing News RSS | `bing-news` | Direct publisher URL + publisher `pubDate` | The general SERP engines return undated hits. |
| Google News RSS | `google-news` | Recent headlines; newer links stay Google redirects | Breadth. Encrypted article links are **not** decoded into guessed publisher URLs. |
| Curated publisher feeds | `publisher-feeds` | The publisher's own feed, read directly | Global indexes reach small regional outlets late or never. Region/topic selected; includes Assam / Northeast India packs. |
| GDELT DOC 2.0 | `gdelt` | Direct publisher URLs, no publication date | Broad international coverage. `seendate` is index-seen, never a publication date. |
| Publisher sitemaps | `sitemaps` | Old articles, with `news:publication_date` when present | **Archive questions.** Every lane above holds a rolling recent window, so "in 2019" had no source at all. |

Routing:

- News query → `bing-news`, `google-news`, `publisher-feeds`, `gdelt`.
- Archive query → `sitemaps`, `publisher-feeds`. Detected from an older named
  span: "in 2019", "between 2019 and 2021", "from 2018-03 to 2018-09",
  "since 2018-03-01". A span ending in the current year is *not* archive, and a
  bare "history" is not either — "history of the roman empire" stays a general
  query.
- Archive queries hold freshness **flat**. For "in 2019" a 2019 article is the
  correct answer; the news half-life would otherwise rank it last.

Bounds (deliberate, and the reason the lanes are polite and predictable):

| Lane | Bound |
|---|---|
| `sitemaps` | 3 publishers, 6 fetch **attempts** each, depth 2, 5 child indexes, 4 MB/document, 1 s per host. `robots.txt` read first; its declared `Sitemap:` preferred. |
| `publisher-feeds` | 4 feeds per query, up to 60 items parsed per feed, 3 MB/feed, parallel across *distinct* hosts, 1 s per host. |

Both are `paginated = False`: an offset is refused rather than silently
returning page 1 again.

### Dates in these lanes

A sitemap can carry two different dates and they are never conflated:

| Sitemap field | Maps to | `date_kind` |
|---|---|---|
| `news:publication_date` | `published_at` | `publication` |
| `lastmod` | `modified_at` | `revision` (only when no publication date) |

A page edited in 2026 is not a page published in 2026. A `lastmod`-only row is
flagged `raw.date_is_revision_only` and is never presented as published then.
When a sitemap gives no `news:title`, the title is derived from the URL slug —
a readable label, not a publisher-authored headline.

### Failure honesty

- Every fetch failing is a typed `source_unavailable`, never an empty success
  that reads as "no coverage exists".
- One dead feed or one unreachable publisher does not empty the lane.
- An HTML human-verification wall raises `verification_required` with the
  provider and marker. It is **not** bypassed, and the other publishers still
  get read. Only HTML is inspected, so a feed whose article title mentions a
  block page is not misread.

## Reading a `SearchResponse`

| Field | Meaning |
|---|---|
| `results[]` | Deduplicated, ranked. `score_breakdown` shows relevance, authority, freshness, agreement. |
| `outcomes[]` | One per engine attempt: `status` (results / empty / failed / skipped), `kind`, `attempts`, `filter_modes`. |
| `paid_fallback` | Whether a configured paid backup was attempted, why, and the coverage of the free-only result set before that call. `attempted=false` does not by itself mean the free results answered the query; inspect `coverage` too. |
| `coverage` | Token-boundary-aware subject coverage (`good` / `partial` / `low` / `unknown`); a non-empty result is not necessarily answer-bearing. |
| `fallbacks[]` | Each switch between engines, with the reason. |
| `no_results_reason` | `none`, `low_coverage` (hits do not address the question), `no_results`, `filtered_out`, or `engines_failed`. |
| `filters.report` | What was post-filtered and how many results were dropped or kept with unknown dates. |
| `dedup_log[]` | Why two hits were merged. |
| `cache` | `hit` / `miss` / `bypass` / `refresh`, with age and freshness. |
| `security_flags` | Prompt-injection, invisible-character, or `test_host` flags on result text. Treat results as data. |
| `degraded` / `degradation` | Boolean plus answered, failed and skipped engine names and skip reasons; a successful query can still be degraded. |
| `shortfall_reason` | `capped`, `deduped`, `filtered`, or `exhausted` when fewer than the requested result count is returned; no results are never padded. |
| `results[].date_evidence` | Date provenance (`snippet_iso`, `snippet_written`, `url_path`) when a result date was extracted locally; blank when supplied only by the engine or unknown. |
| `news` | News diagnostics: `is_news`, `is_archive`, the detected window and its evidence, `with_publication_date`, `pages_read`, `dates_corroborated`, `topic_matched`, `high_confidence_dates`. Empty for non-news queries. |
| `events` | Story-level view: `clusters[]` (member `urls`, distinct `sources`, `first_report`, `latest_update`, `primary_url`), plus `story_count`, `source_count`, `dated_story_count` and a `note` explaining any exclusion. Publication dates only. Empty for non-news queries. |
| `trends[]` | Coverage signals: `topic`, `score`, `window`, `source_count`, `story_count`, `evidence[]` (the counts behind the score), `representative_urls`. A visible heuristic — not an official trending list, not a probability, not comparable across queries. |

## Filter support by engine

| Filter | duckduckgo | bing | mojeek | wikipedia | gdelt | semantic-search (Exa) | paid-backup |
|---|---|---|---|---|---|---|---|
| date_from / date_to | post-filtered | post-filtered | post-filtered | post-filtered | native + post-filtered | post-filtered | post-filtered |
| include_domains | emulated (`site:`, first domain) + post-filtered | same | emulated + post-filtered | post-filtered | post-filtered | post-filtered | post-filtered |
| exclude_domains | post-filtered | post-filtered | post-filtered | unsupported | post-filtered | post-filtered | post-filtered |
| file_type | emulated (`filetype:`) + post-filtered | same | emulated + post-filtered | unsupported | post-filtered | post-filtered | post-filtered |
| region | native (`kl`) | unsupported | unsupported | unsupported | unsupported | unsupported | unsupported |
| language | unsupported | native (`setlang`; auto-hint) | unsupported | native (edition selected; auto-detected first) | post-filtered | unsupported | post-filtered |

Filters an engine cannot apply are reported `unsupported`, never faked.
Undated results are kept and counted (`date_unknown_kept`). The intent-routed
Crossref, arXiv, Stack Exchange, and GitHub adapters post-filter the same
structured domain/date/file-type constraints; the original `site:` path scope
is separately enforced by the orchestrator.

## Failure taxonomy and retries

Every failed engine attempt is classified (`iralens/reliability.py`):

| kind | meaning | retried? | counts toward breaker? |
|---|---|---|---|
| `captcha` | block page detected (captcha / unusual-traffic markers) | no | yes |
| `rate_limited` | 429 / rate-limit markers | no | yes |
| `layout_changed` | results markers present but no parseable hits | no | yes |
| `transient` | timeout, 5xx, connection reset | yes (backoff) | yes |
| `unavailable` | anything else (bridge missing, engine down) | no | yes |
| `empty` | engine answered, zero hits | no | no (counts as success) |
| `circuit_open` | engine skipped by the breaker | — | — |

Only transient failures are retried, with exponential backoff
(`retry_max_attempts` = 3, `retry_base_delay_seconds` = 1.0,
`retry_max_delay_seconds` = 8.0). Retrying a captcha or a rate limit makes
the block worse, so those are never retried.

## Persistent circuit state

The search path keeps circuit state in
`~/.iralens/state/search-health.sqlite3` (override root: `IRALENS_HOME`),
shared across processes and restarts:

- 3 (`breaker_failure_threshold`) consecutive non-block failures open an
  engine circuit for 300 s (`breaker_cooldown_seconds`).
- A detected CAPTCHA or 429 opens the circuit immediately for 900 s
  (`breaker_block_cooldown_seconds`); repeated failures grow the cooldown
  exponentially up to six hours.
- While open, an engine is reported `status="skipped"`. After cooldown, one
  half-open probe is permitted across local processes; success closes the
  circuit, failure reopens it.
- SearXNG endpoints have per-instance durable cooldowns, so one failed
  instance is avoided while the rest of the pool stays usable.
- The database holds engine/host identifiers, counters, and coarse latency
  estimates only — never queries, snippets, content, or API keys. If it is
  unavailable or read-only, search fails open.

## Concurrency

The global gate allows 20 concurrent searches (`search_max_concurrent`) with
an acquire timeout (`search_acquire_timeout_seconds`); a per-site gate
(`search_per_site_concurrent`, default 3) keeps simultaneous connections to
any single provider polite; a 300-second answer cache
(`cache_search_ttl_seconds`) answers repeated queries before any engine slot
is taken.

## Caching

`iralens/cache.py` stores JSON files under `~/.iralens/state/cache/`, one
per key, outside the repository:

| What | Namespace | TTL | Cached? |
|---|---|---|---|
| Search responses | `search.v1` | `cache_search_ttl_seconds` (300) | yes, only when there are results and no engine failed |
| Static page reads | `page.v1` | `cache_page_ttl_seconds` (3600) | yes, when markdown is non-empty |
| Browser page reads | — | — | **never** (the browser can hold session state) |
| Authenticated content | — | — | **never** (`cacheable=False` is required) |

Keys hash the namespace and the full request (query, filters, options,
engine chain), so different filters or engines never share an entry.
`SearchOptions.cache` takes `use` (default), `bypass`, or `refresh`
(write-only). Responses report `cache.status`, `age_seconds`, and `fresh`.
Caching never hides failures: a degraded search is not stored, so the next
call retries live. Disable everything with `IRALENS_CACHE_ENABLED=false`.

## Configuration

Every knob lives in `iralens/settings.py` and reads from `config.yaml` or
`IRALENS_<KEY>` environment variables, e.g.
`IRALENS_SEARCH_ENGINES=duckduckgo,bing,wikipedia`,
`IRALENS_SEARCH_ADAPTIVE_QUERIES=false` to restore eager reformulation,
`IRALENS_SEARCH_SPECIALIST_ENGINES=false` to disable intent-routed APIs,
`IRALENS_SEARXNG_INSTANCES`, or
`IRALENS_BACKUP_SEARCH_PROVIDER=brave|serper|tavily` with
`IRALENS_BACKUP_SEARCH_API_KEY` (never called unless both are set).
Quality-based paid fallback is separately opt-in with
`IRALENS_SEARCH_PAID_FALLBACK_ON_LOW_COVERAGE=true`.

News lanes have their own switches. Turning one off means the lane is simply
not routed — it is never reported as a failure:

| Setting | Default | Effect |
|---|---|---|
| `news_engines_enabled` | `true` | Route Bing/Google News RSS. |
| `news_publisher_feeds_enabled` | `true` | Read curated publisher feeds (the regional lane). |
| `news_archive_enabled` | `true` | Use publisher sitemaps for archive questions. With this off, a historical news question has no archive source. |
| `news_events_enabled` | `true` | Build `events` and `trends` for news queries. |
| `news_trend_window_days` | `2` | Lookback window for coverage-velocity signals. |
| `news_verify_dates` | `true` | Read the top publisher pages to corroborate dates. |
| `news_verify_top_n` | `4` | How many pages to read for verification. |

## Source policy

**Review before commercial or high-volume deployment.** This inventory is
engineering documentation, not a legal opinion, and passing a technical
benchmark does not establish permission to automate queries. Check each
source's current terms for your jurisdiction, volume, and use case.

| Source | IraLens behavior | Key/host dependency | Review required |
|---|---|---|---|
| DuckDuckGo HTML/lite | Requests public results pages and parses HTML. | No provider key; DDG receives the query and caller network identity. | Verify current terms, permitted automation/rate, robots/technical restrictions, caching, and result-display rules. |
| Bing HTML | Requests public search HTML; parser is experimental. | No provider key; Microsoft receives the query and caller network identity. | Verify current Microsoft/Bing terms and any published API alternatives. |
| Mojeek HTML | Tertiary public-results fallback; an 8-second cap and circuit breaker apply. | No provider key; Mojeek receives the query and caller network identity. | Verify current terms, permitted automation/rate, caching, and result-display rules. |
| Wikipedia / MediaWiki API | Official `list=search` API, identifying User-Agent, ≥1 s between calls. | No API key; Wikimedia receives the query. | Verify current API etiquette, rate guidance, attribution, and reuse obligations. |
| GDELT DOC 2.0 | Public news article-list API, intent-routed for current-event queries, paced at ≥1 s per process. | No API key; GDELT receives the query. | Verify current API limits, terms, attribution, and source reuse obligations; index time is not publication time. |
| Crossref | Official works API, used only for scholarly-paper intent; paced at ≥1 s per process. | No API key; Crossref receives the subject query. | Review current API etiquette, attribution, and reuse obligations. |
| arXiv | Official Atom API, used only for scholarly-paper intent; paced at ≥3 s per process. | No API key; arXiv receives the subject query. | Review current API etiquette, attribution, and reuse obligations. |
| Stack Exchange | Official advanced-search API, used only for technical/software intent; paced at ≥1 s per process. | Public endpoints need no key but have quota limits; Stack Exchange receives the query. | Review current API terms, quota, attribution, and content licensing. |
| GitHub REST search | Official repository/issue/release endpoints; authenticated code search is deliberately not used. | Public calls need no key (anonymous quota applies); an optional GitHub token raises quota. | Review GitHub API terms, quota, attribution, and content licensing. |
| SearXNG | Contacted only when an operator configures an instance; the bundled stack runs privately. | Self-hosted or explicitly configured endpoint; forwards to its configured upstream engines. | Review SearXNG and each enabled upstream engine's terms, rate limits, data handling, and deployment jurisdiction. Self-hosting does not grant upstream permission. |
| Exa bridge | Optional external `mcporter` tool, not installed or invoked by default. | User-configured account/provider. | Review the configured provider contract, retention, quotas, resale, and output terms. |
| Brave / Serper / Tavily backup | Optional direct provider adapter; not called unless provider and key are configured. | Paid key held in config/environment, sent over HTTPS with a same-origin redirect policy. | Review provider contract, key handling, quotas, data processing, and failover disclosure. |
| Remote reader (`r.jina.ai`) | Opt-in fallback only after local direct reading fails; off by default. | Third party receives the page URL and content request. | Review service terms, privacy/data retention, and rights to submit pages. |

The keyless adapters are not an independently crawled or licensed search
index. Self-hosting components does not change upstream terms. If a provider
blocks requests or its terms are unclear, disable that backend rather than
rotating endpoints to work around a restriction.

## Provider wall diagnosis (M1, 2026-12-15)

The 2026-12-14 audit found DuckDuckGo and Mojeek circuit-open from shared CI
addresses. Diagnosis via fixtures (`tests/fixtures/search/ddg_captcha.html`,
`mojeek_blocked.html`, `tests/test_engine_wall_diagnosis.py`):

- **The walls are the provider's, not ours.** Both engines serve interstitials
  (DDG anomaly modal / rate-limit pages) to datacenter addresses. IraLens
  classifies them as typed refusals (`captcha`, `rate_limited`) — never as
  "no results", never bypassed — and the circuit breaker opens honestly.
- **What was ours and is now fixed:** the DuckDuckGo and Bing backends crashed
  on a `None` context (`context.config` dereference) instead of degrading to
  the default timeout. Fixed; the wall fixtures pin the typed-refusal path.
- **What the mesh does about it:** redundancy now comes from provider
  diversity (Marginalia, Mwmbl, Common Crawl and the optional free-tier
  lanes), counted over *general indexes only*. A walled lane is one honest
  circuit-open in the diagnostics — not a reason to work around the
  provider.

### Stract lane retired (verified 2026-12-15)

The Stract search service is gone: the `StractOrg/stract` repository is
archived (GitHub API reports `archived: true`, last push 2025-03), and the
`stract.com` domain now serves an unrelated product (observed live: the old
`/api/search` path redirects cross-origin and `/beta/api/search` returns
404). IraLens keeps the adapter registered — it targets the documented
`POST /beta/api/search` API and will serve a **self-hosted** Stract
instance — but Stract is removed from the default chain and cannot count
toward redundancy while no instance serves the index.
