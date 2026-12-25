# IraLens HTTP API

The HTTP service exposes IraLens search and page-reading to remote agents. It
uses only Python's standard-library HTTP server; the normal `iralens` package
dependencies are sufficient.

## Install and start

From a checkout:

```bash
python -m pip install .
# local-only by default; no service key required on loopback
iralens-api
# or: iralens serve
```

For a remotely reachable bind, configure a strong service token first:

```bash
export IRALENS_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
IRALENS_API_HOST=0.0.0.0 IRALENS_API_PORT=8000 iralens-api
```

A non-loopback host without `IRALENS_API_KEY`, or with a token shorter than
32 characters, is rejected at startup. Clients
may send `Authorization: Bearer <token>` or `X-API-KEY: <token>`. The health
route is intentionally unauthenticated; search, read, and metrics routes are
authenticated when a token is configured. Do not put the token in a URL.

For a bundled local deployment, from the repository root:

```bash
export IRALENS_API_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export SEARXNG_SECRET="$(python -c 'import secrets; print(secrets.token_hex(32))')"
docker compose up --build -d
```

The Compose stack keeps SearXNG on the container network and publishes only
the IraLens API. `IRALENS_HOME` is a named volume, so caches and persistent
health state survive restarts. Build and smoke-test the image on your target
host before relying on it; see `KNOWN_LIMITATIONS.md`.

## Human verification handoff

`POST /v1/read` enables human handoff by default. It accepts optional
`handoff: "ask"` (also `"on"`) or `"off"`, and `handoff_timeout` (seconds).
When a CAPTCHA or bot-check interstitial requires a human, the API
returns HTTP `202` and `human_verification_required`, with handoff ID, local
owner-only screenshot path, challenge, resume hint and expiry. The original API
process stays alive. `GET /v1/challenges` lists public status;
`GET /v1/challenges/{id}` checks one; `GET /v1/challenges/{id}/screenshot`
serves the PNG (also linked as `screenshot_url` in the `202` response);
`POST /v1/challenges/{id}/resolve` accepts
`{"answer":"..."}` or `{"done":true}`; `POST /v1/challenges/{id}/abort` aborts
it. These routes use the same API authentication as reads. Public status never
contains the operator answer. The operation result is available in status after
success; no automatic bypass is performed.

## Routes

| Method / path | Auth | Purpose |
|---|---|---|
| `GET /health` (also `/healthz`, `/v1/health`) | no | Liveness only; `200` means the HTTP process responds, not that upstream search is healthy. |
| `POST /v1/search` | yes when configured | Native `SearchResponse`, including per-engine outcomes, fallback reasons, ranking, filters, cache state, and security flags. |
| `GET /v1/search?q=...&count=5` | yes when configured | Native search response; useful for simple clients. |
| `POST /v1/tasks` | yes when configured | Task-first deliverable, clarification, verification, and optional asynchronous progress. `202` when running. |
| `GET /v1/tasks/{task_id}` | yes when configured | Poll a task; returns the latest persisted snapshot without starting more work. |
| `POST /search` | yes when configured | Serper-shaped basic web-search request/response for a simple base-URL swap. It returns `organic` entries plus an `iralens` diagnostics object; it is not a complete replacement for every Serper product (news, images, maps, etc.). |
| `GET /search?q=...&num=5` | yes when configured | Same compatibility shape. |
| `POST /v1/read` | yes when configured | Read a public URL locally and return an `Artifact`. SSRF protections still apply. |
| `GET /v1/health/search` | yes when configured | Snapshot of persistent engine circuits, cooldowns, and local state-store availability; it issues no upstream request. |
| `GET /metrics` | yes when configured | Process-local Prometheus counters and latency histogram. No query text is used as a metric label. |

Search accepts either `query` or `q`, plus `max_results`/`limit`/`count`/`num`,
`filters`, `options`, and optional `engines`. The optional `timeout_seconds`
can be supplied in `options` or at the top level; GET also accepts
`timeout_seconds` or `timeout` as a query parameter. It is a positive number
of seconds (fractional values are supported) and cannot exceed the configured
`search_timeout_seconds` (45 by default). The remaining budget is shared by
providers, pacing, gate waits and retries; `budget` reports the effective
limit, elapsed time, global exhaustion, and provider slices that yielded to
fallback. Limits and query validation are identical to the Python API. A
search for which every source failed returns HTTP `503` **and** a structured
body whose `no_results_reason` is `engines_failed`; a globally exhausted
search without results also returns `503`, but reports `budget_exhausted`.
An honest zero-results answer is HTTP `200`.

Example native call:

```bash
curl -sS http://localhost:8000/v1/search \
  -H "Authorization: Bearer $IRALENS_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"query":"solar cell efficiency","max_results":5,
       "options":{"cache":"bypass","timeout_seconds":10},
       "filters":{"include_domains":["nrel.gov"]}}'
```

Example page read:

```bash
curl -sS http://localhost:8000/v1/read \
  -H "X-API-KEY: $IRALENS_API_KEY" -H 'Content-Type: application/json' \
  -d '{"url":"https://example.org/","mode":"auto","max_chars":12000}'
```

### Response diagnostics: the provider mesh

`SearchResponse.providers` (new in the mesh milestone) reports quota spend and
routing decisions for every provider the query touched. `null` for providers
that were not in play, so an ordinary keyless query answers with
`providers: {}`:

```json
"providers": {
  "brave": {"used": 3, "remaining": 1997, "window": "month"},
  "duckduckgo": {"used": null, "remaining": null, "window": null}
}
```

`used` is spent-in-window quota; `remaining` is `null` for unlimited
(keyless) lanes. The same snapshot is in `iralens doctor` under `providers`,
together with which free-tier keys are configured (values are never printed).
A dead page read may be recovered from the Wayback Machine: the artifact then
carries `retrieval_method: "archive:wayback"` and the capture timestamp in
`metadata.archive` — see [Reading pages and
documents](reading-pages-and-documents.md).

## Task mode

`POST /v1/tasks` accepts `request`, `options`, `task_id`, `action` (`status`,
`continue`, `accept_partial`), `answer`, and `wait` (default true). The task
returns a deliverable, requirements, verified evidence, attempts, conflicts,
and a `task_id`. It may return `clarification_needed` before searching, `running`
with HTTP `202`, `partial`, `accepted_partial`, `could_not_verify`, or `complete`.
Read [Task mode](tasks.md) for completion semantics and browser-free defaults.

## Limits and operations

- Request bodies are limited to 1 MiB. Active request workers default to 8
  (`IRALENS_API_MAX_WORKERS`) and can be capped from the CLI. Search concurrency
  is separately limited by IraLens settings.
- `GET /health` is a liveness check. `/metrics` provides process-local
  Prometheus request counts and search latency; it does not prove search-source
  availability. Monitor source outcomes, the `engines_failed` rate, latency,
  and SearXNG container health separately.
- The HTTP process uses one shared IraLens facade. Browser operations are
  serialized by the engine; run a separately sized worker pool for heavier
  browser workloads.
- Logging omits query strings, request bodies, credentials, and upstream
  exception text. Reverse proxies and hosting platforms must be configured the
  same way; their default access logs may include query strings.
- The service is HTTP-only and single-node. Put it behind TLS, authentication
  controls/rate limits at the edge, and a firewall. Do not expose the SearXNG
  container port publicly. SQLite health state is for one host/local process
  group; sharing it over an arbitrary network filesystem or using several API
  replicas is not a supported deployment.

## Replacing a paid service

For a client that supports a Serper-style request/response, the base URL can be
changed from the provider's `/search` endpoint to `https://<your-host>/search`
and the client credential changed to the IraLens service token. Other clients
can call `/v1/search` with `query` and parse the normalized IraLens schema.
The protocol is not byte-for-byte compatible with Brave, Tavily, Google CSE,
or every Serper feature. Search quality, freshness, uptime, capacity, support,
terms compliance, and semantic parity are not guaranteed; run the comparison
benchmark before relying on a swap. The structured response's `paid_fallback`
block records whether a configured paid backup was attempted and the
keyless-only coverage before that decision. The frozen benchmark reports a
`free_replacement_rate` only for a gold top-5 hit with no paid-backup attempt;
that metric requires a live run and is not currently measured at 90%.
