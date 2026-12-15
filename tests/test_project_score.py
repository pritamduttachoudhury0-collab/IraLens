"""H-4: project_score.py runs from a clean clone and never fakes the audit."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from benchmarks import project_score as ps


def test_default_baseline_paths_are_in_repo() -> None:
    """The vendored slot lives in the repo, not in /tmp (H-4)."""
    for path in (ps.DEFAULT_BASELINE, ps.DEFAULT_FAILURES, ps.DEFAULT_EVALUATIONS):
        assert "benchmarks/audit3000/baseline" in str(path)
        assert str(path).startswith(str(ps.REPO))


def test_explicit_missing_baseline_exits_2(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "argv", ["project_score.py",
                                     "--baseline", str(tmp_path / "nope.jsonl")])
    assert ps.main() == 2


def test_offline_fallback_is_labeled(monkeypatch, tmp_path: Path,
                                     capsys) -> None:
    """No vendored capture -> offline-pipeline baseline, loudly labeled;
    audit manual evaluations report n/a, never a fabricated number."""
    monkeypatch.setattr(ps, "OUT_DIR", tmp_path)
    monkeypatch.setattr(ps, "OFFLINE_BASELINE", tmp_path / "baseline-offline.jsonl")
    monkeypatch.setattr(ps, "DEFAULT_BASELINE", tmp_path / "missing.jsonl")
    monkeypatch.setattr(ps, "DEFAULT_FAILURES", tmp_path / "missing-f.jsonl")
    monkeypatch.setattr(ps, "DEFAULT_EVALUATIONS", tmp_path / "missing-e.jsonl")

    def fake_pipeline(rows, out_dir):
        out_dir.mkdir(parents=True, exist_ok=True)
        record = {"query_id": "q1", "query": "test query", "claim_state": "missing",
                  "search": [], "coverage": {}, "response": {"results": []},
                  "error": None, "time_to_first_token": 1.0}
        (out_dir / "records-offline.jsonl").write_text(json.dumps(record) + "\n",
                                                       encoding="utf-8")
        return 0

    monkeypatch.setattr("benchmarks.run_audit3000.run_offline_pipeline", fake_pipeline)
    monkeypatch.setattr(sys, "argv", ["project_score.py"])
    assert ps.main() == 0
    out = capsys.readouterr().out
    assert "OFFLINE-PIPELINE capture over the stub provider, NOT the audit's live capture" in out
    assert "no defect at all" in out and "n/a" in out
    payload = json.loads((tmp_path / "projection.json").read_text(encoding="utf-8"))
    assert payload["offline_stub_baseline"] is True
    assert payload["audit_evaluations_vendored"] is False
    assert "NOT the audit's live capture" in payload["baseline_source"]
