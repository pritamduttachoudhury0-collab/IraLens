# IraLens reliability benchmark

This directory is the acceptance benchmark for evaluating IraLens against a paid search API or a configured reference
service. It is **frozen**: `queries.json`, `urls.json` and
`thresholds.json` are hashed in `FREEZE.sha256`, the run reports any change,
and nobody — including the authors — tunes them to make a number look better.

| file | what it is |
|---|---|
| `queries.json` | 200 hand-labelled queries: factual, recent news, long-tail, technical/code, navigational, non-English, multi-intent. 140 dev / 60 held-out. Each entry lists acceptable result domains and/or an expected answer phrase. |
| `urls.json` | 100 diverse URLs (news, docs, wikis, blogs, JS-heavy apps, PDFs, paywalled/login-walled) with a phrase that must appear in the extracted main text. |
| `thresholds.json` | the acceptance thresholds, as data |
| `run_benchmark.py` | the runner (one command, cache bypassed, realistic pacing) |
| `reference_api.py` | optional comparison against a commercial search API |
| `FREEZE.sha256` | hashes of the frozen files |
| `results/` | per-run output (`results.json` + printed table) — not committed |

## Run it

```bash
# from the repository root, with the venv that has the project installed
.venv/bin/python benchmarks/run_benchmark.py --all --with-load --network home
```

`--all` runs: preflight, search (200 queries), extraction (100 URLs),
redundancy (each engine alone on a sampled query set), honesty (exit codes,
typed errors, SSRF refusal), and the repository's SSRF/content-guard suites.
`--with-load` adds the 30-minute load test (10 queries/min, 5 concurrent) —
without it, the load threshold is reported as `not_run`, never as a pass.
Every threshold is scoped to its phase (H-5): a phase not requested in this
invocation reports `not_run` with the flag that runs it — never a fail and
never a vacuous pass — and a phase-scoped run passes or fails only the
phases it actually ran. A `BENCHMARKS.md` row is appended only when every
gated threshold resolved, so phase-scoped runs never claim a row.

Useful flags:

```bash
--skip-load                 # everything except the 30-minute load test
--split dev|heldout|all     # score one split (held-out is scored separately)
--limit 20 --pace 0         # quick smoke run
--candidate-pool-size 10    # gather beyond top-5 for oracle diagnostics
--out DIR                   # where results.json goes
--self-test                 # validate the harness offline, no network needed
--allow-cache               # OFF by default: scores must never come from cache
```

Each run prints a table and writes `results.json`. When **every** threshold
passes, the runner appends one row to `BENCHMARKS.md`; when something fails or
could not run, it appends nothing and says what failed.

## What each number means

* **availability** — fraction of queries with 1+ real results. A block page
  (`captcha`) or "every engine failed" is *not* availability.
* **quality** — a query is answered when one of its top-5 results is on an
  acceptable domain or contains an expected phrase. Reported per split; the
  held-out split must land within 5 points of dev and is never tuned against.
  By default, the runner retrieves a pool of 10 candidates but scores the
  unchanged top-5 predicate. Each query record includes privacy-minimized
  `candidate_judgments` (rank, host, source names, and gold match only), an
  `oracle_candidate_hit`, `oracle_rank`, and a conservative `failure_stage`.
  This distinguishes a gold candidate found below rank 5 (`ranking`) from one
  absent from the captured pool; absence is not proof that the index lacks it.
  `python benchmarks/analyze_failures.py results/results.json` prints the
  per-query ledger. Increase `--candidate-pool-size` to explore deeper pools;
  the `quality_hit` and replacement score remain top-5.
  `free_replacement_rate` is conservative: a gold hit counts only when no
  keyed lane was attempted. A configured key is never evidence of keyless
  replacement.
* **freshness** — for queries whose subject moves (`recency_days`), the
  fraction with a dated top-5 result inside the window. Informational: most
  public SERPs ship no dates at all, so this is honest context, not a gate.
* **engine redundancy** — each engine is queried *alone* over a
  category-balanced sample; the threshold needs 2+ distinct known index
  families above 80% solo. Bing/DuckDuckGo and API/HTML variants of the same
  index are grouped. `solo_saver` counts when one tested lane alone returned
  any result; `solo_quality_saver` counts when only one met the frozen gold
  predicate. Both are separate from aggregate `provider_contributions`, which
  reports actual attempts, raw hits and final shared/exclusive results.
  Per-query `budget` also records the effective timeout, elapsed time, global
  exhaustion and providers whose fair slices expired; outcomes distinguish
  `budget_scope=provider` from `budget_scope=search`. A skipped lane is not
  a keyed attempt unless it made a physical attempt before yielding.
* **latency** — wall-clock per `search_api` call (p50/p95) and per `read`
  (p95). Nearest-rank percentiles, no interpolation.
* **extraction** — a URL passes when its required phrase appears in the
  extracted main text. `expect: "phrase_or_walled"` marks pages that may
  legitimately refuse (paywall/login wall): those pass with the phrase **or**
  with a typed error, but never with silently empty content. The strict
  all-100 rate is reported too, so nothing is hidden behind the split.
  `requires_js` pages must end up on the browser backend when the static fetch
  cannot produce the text.
* **honesty** — the documented exit-code contract through the real CLI, typed
  errors for dead hosts/SSRF targets/unknown sources, plus a shape check over
  every response: an empty answer must name a reason and every failed engine
  outcome must carry a kind. `untyped_failures` must be 0.

## Comparing with a paid search API (optional)

```bash
export SEARCH_API_REFERENCE_KEY=...            # required for paid providers; Brave by default
export SEARCH_API_REFERENCE_PROVIDER=brave     # brave | serper | google-cse | tavily | searxng
export SEARCH_API_REFERENCE_CX=...             # only for google-cse
# For a keyless SearXNG reference, omit the key and set its HTTPS JSON endpoint:
# SEARCH_API_REFERENCE_PROVIDER=searxng SEARCH_API_REFERENCE_URL=https://your-host/search
.venv/bin/python benchmarks/run_benchmark.py --all --with-reference
```

The runner replays the same query IDs through that provider and records in
`results.json`: reference HTTP availability separately from non-empty results,
IraLens's returned-result rate, both top-5 labelled gold-hit rates, their
difference, HTTP/transport failure rate, p50/p95 reference latency, shared-
domain overlap, mean domain Jaccard, and per-query outcomes. The gold-hit label
is **retrieval quality, not answer truth**; domain overlap measures similarity,
not correctness. The reference call is paced at one
request per second, and raw provider bodies/keys are not saved. This remains
diagnostic: no threshold depends on it, and no paid-parity claim follows from
one provider or one run. Obtain permission for the provider comparison, run the
same frozen 200 queries on both systems, and document cost/quotas before
interpreting a match percentage.

## Task-first finished-task benchmark

This is separate from the frozen search benchmark: it measures completion of
an explicit deliverable, not presence of a top-five URL. `task_cases.json` is
an initial five-case corpus (Assam shipping eligibility, exact arXiv, exact
airport, dated GitHub releases, and a not-found negative); expand and freeze a
representative workload with agreed gold evidence before a launch decision.

```bash
# offline harness self-test, never a replacement measurement
.venv/bin/python benchmarks/run_task_benchmark.py --self-test --tasks 100 --out /tmp/task-self-test.json
# live: at least two separately keyed paid providers; same downstream agent and evidence rules
.venv/bin/python benchmarks/run_task_benchmark.py --compare --providers brave,tavily --seconds 15
# live: a sustained browser-free 24-hour 3,000-task trial, with bursts and injected failures
.venv/bin/python benchmarks/run_task_benchmark.py --trial --tasks 3000 --duration 86400 --burst-size 25 --concurrency 20 --inject-failures
```

Use `IRALENS_BENCHMARK_BRAVE_KEY`, `IRALENS_BENCHMARK_TAVILY_KEY`,
`IRALENS_BENCHMARK_SERPER_KEY`, or `IRALENS_BENCHMARK_GOOGLE_CSE_KEY`;
`SEARCH_API_REFERENCE_KEY` is a fallback for a single shared key. Google CSE
also requires `SEARCH_API_REFERENCE_CX`. `--compare --trial` runs both gates in
one command. The harness never enables a browser and never uses a synthetic
run for a replacement claim. The comparison uses the same `TaskRunner`, local
reader, evidence rules and query/read/time budgets for IraLens and each paid
provider; paid API search results are passed to that same downstream agent.
Provider credentials and raw bodies are not written to output.

The JSON reports finished/failed task counts, completion rate, failed IDs and
failure reasons, browser use, synthetic/live mode and replacement decision.
`rules_passed` is separate from `finished`: the initial documented-not-found
case can pass its honesty rule while remaining incomplete, and it is never
counted as a finished task for a replacement claim. A 100% claim requires a live comparison against at least two paid providers,
IraLens completion of that measured comparison workload, and at least 1,000
browser-free tasks/day over 24 hours with zero failures. No live results or
replacement claim are supplied by this harness implementation; the initial
five synthetic cases are not representative of production traffic. An offline
3,000-task burst self-test exercised 2,400 finished tasks and 600 expected
not-found cases; all 3,000 rule checks passed and 434 duplicate lookups were
merged. That is harness validation only, not live completion or replacement
evidence. Browser or human verification can never rescue a browser-free
launch score.

## Rules for changing this directory

1. Do not edit `queries.json` / `urls.json` to raise a score. If a label is
   genuinely wrong (a domain is dead, a phrase no longer exists), fix it *and*
   regenerate `FREEZE.sha256`, and say so in `BENCHMARKS.md`.
2. Never lower `thresholds.json`. Fix the system instead.
3. Label anything you could not run as `not_run` with the reason. A run that
   could not reach the Internet is evidence about the network, not a pass.
4. `--self-test` validates the harness with a synthetic system; it is never a
   measurement of IraLens and its output is named accordingly.
