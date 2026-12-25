# Task mode

Task mode sits above `search`: it turns a request into a deliverable and a
short list of requirements, resolves the entity before discovery, and marks
requirements verified only from read source passages. It is deterministic and
browser-free by default; the optional browser and human verification are not
needed for the launch score.

## Call it

```bash
iralens task "Find five suppliers shipping to Assam" --json
# status: clarification_needed; asks for product/category, without searching

iralens task "Find five solar panel suppliers shipping to Assam" --json
iralens search "Find five solar panel suppliers shipping to Assam" --task
iralens task --task-id task-... --status --json
iralens task --task-id task-... --continue --json
iralens task --task-id task-... --accept-partial --json
```

```python
from iralens import IraLens, TaskOptions

with IraLens() as lens:
    report = lens.task("Find five suppliers shipping to Assam")
    if report.plan.question:
        report = lens.task(task_id=report.task_id, action="continue", answer="solar panels")
    print(report.render_text())
    print(report.status, report.complete, report.progress)
```

MCP exposes `task` with `request`, `options`, `task_id`, `action`, `answer`,
`wait`. HTTP exposes `POST /v1/tasks` and `GET /v1/tasks/{task_id}`; a running
response is HTTP `202`, while clarification and finished outcomes are `200`.
`wait=false` returns a progress snapshot while the MCP/HTTP process continues.
On CLI, `--no-wait` or `--response-seconds` starts a detached local worker so
work continues after the CLI exits; state remains under `~/.iralens/state/tasks`.

## Options

| key | default | meaning |
|---|---:|---|
| `max_candidates` | 15 | maximum candidates per discovery route |
| `max_queries` | 8 | distinct search routes per run/continuation |
| `max_reads` | 36 | page reads per run/continuation |
| `max_seconds` | 45 | overall task budget; continuation gets a fresh budget |
| `response_seconds` | unset | optional progress snapshot; work continues in the background |
| `per_lookup_seconds` | 8 | per-search budget; independent lookups run concurrently |
| `concurrency` | 6 | independent lookup workers |
| `max_refresh` | 2 | stale, previously used routes refreshed per task |
| `cache` | true | reuse fresh local evidence and routes |
| `refresh` | false | bypass evidence cache and refresh known routes used by this task |
| `browser` | false | optional browser fallback; off for browser-free launch measurement |
| `context` | `{}` | structured hints: `company`, `product`, `location`, `date`, `identifier`, `url`, `airport`, `iata`, `expected` |
| `requirements` | `[]` | strings or objects with `id`, `text`, `kind`, `target`, `expected`, `entity`, `location`, `date`, `domain` |
| `kind` | inferred | `commercial`, `research`, `monitoring`, `general` |
| `deliverable` | inferred | optional deliverable description |

A customer AI may pass a Python `planner(request, context)` or
`summarizer(report)` hook. The planner may suggest entity hints, a deliverable,
or requirements; it cannot set verification status. The summarizer receives a
copy and can change wording only. No model or account is required.

## Completion and evidence

- `clarification_needed`: one missing detail would change the answer; no
  search is issued. The `question` has one field and optional suggestions.
- `running`: a progress snapshot; `task_id` can be polled or continued.
- `complete`: every required item is verified. Five names alone do not complete
  a request for five suppliers shipping to Assam: each supplier needs primary
  shipping evidence, and distinct supplier identities must be established.
- `partial`: some requirements are verified; `next_actions` offers `continue`
  and `accept_partial`. Acceptance is explicit and does not change `complete`
  to true.
- `could_not_verify`: no requirement could be verified. `attempts` distinguish
  `not_found`, `blocked`, `failed`, and `timeout`; `conflicts` distinguish
  disagreement. Not found never means something never existed.
- `accepted_partial`: the customer explicitly accepted incomplete work.

`verification_status` is `verified`, `partial`, `not_found`, `blocked`,
`conflicting`, or `failed` after execution (`clarification_needed` before a question is
answered). Conflicts are surfaced separately; a primary-source conflict
without a dated original remains unresolved. A verified fact deliverable
includes its supporting passages and source URLs, not only a checklist.

Each evidence item records source URL, canonical URL, exact supporting
passage, source type, role, retrieval time, publication/revision date when
known, and the requirement it supports. Directory listings discover leads;
they do not verify vendor shipping. Primary sources are preferred in conflicts;
conflicting primaries remain unresolved unless dated originals settle them.
An archive is labelled archive, not live evidence; it cannot prove current
shipping or bypass a CAPTCHA/paywall. For an explicitly historical request,
an archive capture is only considered when its capture date matches the
requested period; capture time is never presented as publication time.

Discovery routes are selected by missing fact: papers use arXiv/Crossref and
exact identifiers; monitoring uses official feeds/releases and publisher
sitemaps; commercial discovery uses public directories/catalogs and vendor
sites; general search finds unfamiliar sources. Independent lookups run in
parallel, duplicate in-flight lookups are merged, and failed routes are not
repeated blindly. Successful routes and supporting passages are cached locally
with kind-specific freshness (monitoring 15 minutes, commercial 24 hours,
research 7 days); only routes a customer actually uses are refreshed, capped
at two per task. No shared index or constant crawl is created.

## Replacement gate

`benchmarks/run_task_benchmark.py` compares **finished tasks**, not result
lists, against at least two paid providers with the same downstream agent,
evidence rules, and time budgets. It also provides a sustained browser-free
trial with bursts and upstream failures. The exact claim **“100% on the
measured workload.”** is emitted only when both live tests run, the trial
covers at least 1,000 tasks/day over at least 24 hours, and IraLens completes
every task under the agreed rules. Offline synthetic self-tests never make a
replacement claim. See [the benchmark guide](../benchmarks/README.md).
