"""H-2: README measured numbers are generated from benchmarks/measured.json."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GEN = REPO / "scripts" / "gen_measured_table.py"
DATA = REPO / "benchmarks" / "measured.json"
README = REPO / "README.md"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(GEN), *args],
                          capture_output=True, text=True)


def test_check_passes_on_repo_state() -> None:
    """The committed README must be exactly what the generator renders."""
    result = _run("--check")
    assert result.returncode == 0, result.stderr


def test_data_rows_are_well_formed() -> None:
    rows = json.loads(DATA.read_text(encoding="utf-8"))["rows"]
    assert rows, "measured.json must not be empty"
    for row in rows:
        assert set(row) == {"what", "result", "date", "evidence"}
        assert all(str(row[k]).strip() for k in row)


def test_tampered_readme_fails_check_and_write_fixes(tmp_path: Path) -> None:
    copy = tmp_path / "README.md"
    text = README.read_text(encoding="utf-8")
    assert "843 passed" in text  # inside the generated table body
    copy.write_text(text.replace("843 passed", "9999 passed", 1), encoding="utf-8")
    assert _run("--check", "--readme", str(copy)).returncode == 1
    assert _run("--readme", str(copy)).returncode == 0
    assert _run("--check", "--readme", str(copy)).returncode == 0
    assert copy.read_text(encoding="utf-8") == README.read_text(encoding="utf-8")


def test_markers_present_exactly_once() -> None:
    text = README.read_text(encoding="utf-8")
    assert text.count("<!-- measured:begin -->") == 1
    assert text.count("<!-- measured:end -->") == 1
