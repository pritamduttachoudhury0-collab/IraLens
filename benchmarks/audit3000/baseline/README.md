# Audit baseline — vendored capture slot

`project_score.py` projects the audit's 3,000-query score onto the fixed
code. It needs the audit's **captured baseline** to do that faithfully:

| file | contents |
|------|----------|
| `iralens.jsonl` | the audit's captured 3,000-query run (one record per query) |
| `failures.jsonl` | the audit's failure index (query → issue ids) |
| `evaluations.jsonl` | the audit's per-query manual evaluations (relevance judgments) |

These files are the audit's evidence bundle and live outside the git tree by
default (they are large capture artifacts). Two ways to supply them:

1. **Drop them in here** (preferred): copy the three JSONLs from the audit's
   evidence bundle into this directory. `python benchmarks/project_score.py`
   then replays the audit's own capture — and the README rows and the PR
   description can point at exact numbers.
2. **Pass paths explicitly**: `python benchmarks/project_score.py
   --baseline /path/to/iralens.jsonl --failures ... --evaluations ...`

To rebuild the three files from an evidence bundle that still has the
uploader's original shape, run `python benchmarks/extract_audit_bundle.py`.

## When the capture is absent (H-4 honesty rule)

`project_score.py` does **not** fail and does **not** pretend. It regenerates
a baseline through the deterministic **offline pipeline** (stub provider,
`run_audit3000.py --offline-pipeline`), caches it at
`benchmarks/results/project_score/baseline-offline.jsonl`, and labels every
derived output:

> OFFLINE-PIPELINE capture over the stub provider, NOT the audit's live
> capture; the projection describes the pipeline's shape under a stub, not
> the audit's findings.

In that mode the audit's manual-evaluation headline `(b) no defect at all`
reports `n/a` (the audit's register records 2,955/3,000 — 45 confirmed
relevance defects — but the tool does not recompute what it cannot see).

Never quote a stub-replay projection as the audit's number. The projection
is not a measurement in any mode; only `run_audit3000.py --live` measures.
