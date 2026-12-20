# Prompt: verify the keyless-search implementation

Copy the prompt below into an agent session with this IraLens checkout. It is a verification task, not permission to change code, edit frozen benchmark data, bypass provider restrictions, or make a production-readiness claim.

---

Verify the current IraLens branch's keyless-search work honestly and reproducibly. Use the checkout exactly as provided; do not switch branches, reset, stash, commit, or push. Do not modify source, tests, settings, benchmark corpora, or thresholds. If you find a defect, document it with evidence and recommend a follow-up rather than silently fixing it.

## Scope

The work under verification includes:

- search failure attribution and candidate-oracle diagnostics;
- a candidate-quality stop rule for fallback/query expansion;
- query compilation for unquoted `site:`, `filetype:`, `after:`, and `before:` operators, preservation of phrases/negative terms, and explicit PASS/FAIL/UNKNOWN constraint evidence;
- a bounded SQLite/FTS5 metadata index, registered as a last-resort local candidate lane when available, with best-effort ingestion of public result metadata.

The local index is supplementary and can be stale. It is not a web crawler or a source of current coverage. The benchmark self-test uses synthetic observations and is **not** evidence of real search quality.

## 1. Record the exact checkout

From the repository root, capture:

```bash
git branch --show-current
git rev-parse HEAD
git status --short
```

The active branch is expected to be `arena/aa4f251d-iralens`. Do not assume the worktree is clean: record its state and preserve all existing changes. If the branch or files do not contain the implementation described above, stop and report the mismatch rather than substituting another revision.

## 2. Offline / repository verification

Run and record the complete output and exit status for:

```bash
git diff --check
(cd benchmarks && sha256sum -c FREEZE.sha256)
.venv/bin/pytest -q
.venv/bin/ruff check \
  benchmarks/run_benchmark.py benchmarks/analyze_failures.py \
  iralens/search/local_index.py iralens/search/queryplan.py \
  iralens/search/reformulate.py \
  iralens/search/engine.py iralens/search/fallback.py \
  iralens/search/engines/__init__.py \
  tests/conftest.py tests/test_benchmark_contributions.py \
  tests/test_live_test_opt_in.py tests/test_local_index.py \
  tests/test_query_plan.py tests/test_search_engine.py \
  --select E9,F,B
```

Ordinary pytest is network-isolated by default: it must not probe public URLs
or enable real network/browser tests just because egress happens to work. Do
not set `IRALENS_TEST_ALLOW_LIVE` during this verification. The opt-in behavior
is pinned by `tests/test_live_test_opt_in.py`.

Confirm FTS5 support in the active Python runtime without touching a user's index:

```bash
.venv/bin/python - <<'PY'
import sqlite3
with sqlite3.connect(":memory:") as db:
    db.execute("CREATE VIRTUAL TABLE fts_probe USING fts5(text)")
print("SQLite", sqlite3.sqlite_version, "FTS5 available")
PY
```

Run the harness self-test only as a check of metric plumbing:

```bash
.venv/bin/python benchmarks/run_benchmark.py --self-test
```

Label its outcome **harness self-test only**. Never cite the synthetic good/bad scores as measured IraLens quality, availability, or provider behavior.

Review the focused tests and confirm they cover: persistent index reads, safely constructed FTS query expressions, private/credential-bearing/sensitive URLs excluded, upsert/source merging and document cap, unavailable-FTS5 behavior, post-filter declarations and pagination, backend registration, and best-effort indexing. Confirm query-plan tests cover operator compilation and constraint verification. If a command cannot run because a tool or dependency is missing, report `NOT RUN` with the cause; do not silently substitute a different test.

## 3. Optional live search measurement (only when permitted and reachable)

Do not run live requests unless the environment has normal provider connectivity and the operator's intended use complies with the providers' current terms and rate limits. Do not use proxies, rotate identities/endpoints, solve CAPTCHAs, or work around blocks. Stop the affected run on rate limiting or a provider refusal and report it as an observation.

If permitted, use the frozen **held-out** queries, cache disabled, a fresh isolated IraLens state directory, and a measured pace of at least two seconds between queries. Do not run a paid/reference comparison without explicit authorization and a legitimately configured key. Do not run the 30-minute load phase unless separately authorized.

Example command from the checkout (choose `--network` to match the actual environment; use `unknown` if you cannot determine it):

```bash
OUT="$(mktemp -d /tmp/iralens-keyless-verify.XXXXXX)"
mkdir -p "$OUT/home"
IRALENS_HOME="$OUT/home" .venv/bin/python benchmarks/run_benchmark.py \
  --search --split heldout --pace 2 --candidate-pool-size 10 \
  --network unknown --out "$OUT/results" --no-benchmarks-md
```

The example runs the held-out search phase only; it does not run extraction, solo-engine redundancy, API honesty, a load test, or a paid comparison. Record the actual query denominator, completed count, quality hits, failures/blocks, cache status, elapsed time, configured engines, and output path. Keep every failed or blocked query in the denominator and preserve its failure classification. Do not describe a partial run as the full frozen corpus. Treat the labels as retrieval-quality judgments, not answer truth.

If the host has no usable Internet/provider access, mark the live phase `NOT RUN — network/provider access unavailable`. Do not infer live quality from a pre-existing benchmark row, offline fixture, self-test, or repository test.

## 4. Inspect the live results without overclaiming

For each returned response with explicit query operators, confirm that:

- operators become structured filters and remain visible in the query-plan diagnostics;
- phrases and negative terms survive query expansion as intended;
- the result verification reports PASS/FAIL/UNKNOWN with evidence, and UNKNOWN is not rewritten as PASS;
- failures and empty results remain distinguishable.

For local-index behavior, rely first on the isolated automated tests. If the live run emits local-index results, identify them as historical metadata matches, not fresh web results. Do not inspect or alter the user's existing `~/.iralens` index; use only the temporary `IRALENS_HOME` above.

## 5. Report

Write a concise verification report to the verifier's own output location (not into the tracked repository) with:

1. branch, commit, and worktree status;
2. each offline command, exit status, and exact test counts;
3. FTS5 availability for the Python runtime used;
4. harness self-test status, explicitly labelled synthetic/harness-only;
5. optional live-run environment, exact denominator/completed count, results, failures, pacing, and output path—or an explicit `NOT RUN` reason;
6. defects, unverified items, and a clear separation between repository verification and live measurements.

Do not claim that IraLens is a reliable paid-search replacement from these checks alone. Do not claim a live quality improvement unless the live frozen queries were actually submitted and the exact denominator and observations are reported. Do not commit or push.
