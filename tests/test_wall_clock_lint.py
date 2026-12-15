# -*- coding: utf-8 -*-
"""The wall-clock lint itself: it must fire on the bug class it exists for.

Rule A catches a test comparing a live clock against a hardcoded date; Rule B
catches hardcoded, clock-rolling dates inside clock-dependent test functions
(the exact shape of the 2026 news-ranking time bomb). The repository's own
test tree must stay clean, so this suite runs the lint over ``tests/`` too —
a new time bomb fails CI the moment it lands.
"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

from scripts.wall_clock_lint import lint_source, repo_test_files

TODAY = date(2026, 6, 15)          # injected into every sample below
IN_WINDOW = (TODAY - timedelta(days=10)).isoformat()      # 2026-06-05
OUT_WINDOW = "2020-01-01"


def _lint(sample: str, tmp_path: Path, name="sample.py"):
    path = tmp_path / name
    return lint_source(path, sample, today=TODAY)


# ------------------------------------------------------------------- rule A
def test_rule_a_flags_live_clock_compared_to_hardcoded_date(tmp_path):
    hazards = _lint(
        "from datetime import date\n"
        "def test_x():\n"
        "    assert date.today() == date(2026, 6, 15)\n",
        tmp_path)
    assert [h.rule for h in hazards] == ["A"]


def test_rule_a_flags_iso_string_comparison(tmp_path):
    hazards = _lint(
        "from datetime import datetime\n"
        "def test_x():\n"
        "    got = datetime.now()\n"
        "    assert got.isoformat()[:10] == '2026-06-15'\n",
        tmp_path)
    assert any(h.rule == "A" for h in hazards)


def test_rule_a_allows_frozen_clock_objects(tmp_path):
    hazards = _lint(
        "def test_x(fake_clock):\n"
        "    assert fake_clock.now() == date(2026, 6, 15)\n",
        tmp_path)
    assert hazards == []


def test_rule_a_waiver_with_reason_silences(tmp_path):
    hazards = _lint(
        "from datetime import date\n"
        "def test_x():\n"
        "    assert date.today() == date(2026, 6, 15)  # wall-clock-ok: frozen by fixture\n",
        tmp_path)
    assert hazards == []


def test_waiver_without_reason_is_not_a_waiver(tmp_path):
    hazards = _lint(
        "from datetime import date\n"
        "def test_x():\n"
        "    assert date.today() == date(2026, 6, 15)  # wall-clock-ok:\n",
        tmp_path)
    assert [h.rule for h in hazards] == ["A"]


# ------------------------------------------------------------------- rule B
def test_rule_b_flags_window_dates_in_engine_test(tmp_path):
    hazards = _lint(
        "def test_x(eng):\n"
        f"    hit = _hit('t', 'https://e/x', '{IN_WINDOW}')\n"
        "    resp = eng.search('q')\n",
        tmp_path)
    assert [h.rule for h in hazards] == ["B"]


def test_rule_b_flags_the_original_time_bomb_shape(tmp_path):
    """The 2026 failure: hardcoded fresh article + live-clock freshness."""
    hazards = _lint(
        "def test_news_ranking(eng):\n"
        f"    fresh = _hit('Fed holds rates', 'https://r/f', '{IN_WINDOW}')\n"
        "    old = _hit('Fed history', 'https://r/o', '2020-01-01')\n"
        "    resp = eng.search('fed rate news')\n"
        "    assert resp.results[0].url == fresh['url']\n",
        tmp_path)
    assert [h.rule for h in hazards] == ["B"]      # one hit: the fresh literal
    assert IN_WINDOW in hazards[0].source


def test_rule_b_allows_old_dates_and_non_engine_functions(tmp_path):
    hazards = _lint(
        "def test_parse():\n"
        f"    assert normalize('{IN_WINDOW}') == '{IN_WINDOW}'\n"
        "def test_engine(eng):\n"
        "    resp = eng.search('q')\n"
        "    assert resp.results[0].published_at == '2020-01-01'\n",
        tmp_path)
    assert hazards == []


def test_rule_b_allows_frozen_freshness_now(tmp_path):
    hazards = _lint(
        "from datetime import date\n"
        "def test_decay():\n"
        "    today = date(2026, 6, 15)\n"
        f"    assert freshness('{IN_WINDOW}', today, 365, 0.5) == 1.0\n"
        "    assert freshness(None, date(2026, 6, 15), 365, 0.5) == 0.5\n",
        tmp_path)
    assert hazards == []


def test_rule_b_allows_explicit_today_injection(tmp_path):
    hazards = _lint(
        "def test_window():\n"
        "    intent = detect_news_intent('q', today=date(2026, 6, 15))\n",
        tmp_path)
    assert hazards == []


def test_rule_b_ignores_re_search(tmp_path):
    hazards = _lint(
        "import re\n"
        "def test_re():\n"
        f"    assert re.search(r'20\\\\d\\\\d', '{IN_WINDOW}')\n",
        tmp_path)
    assert hazards == []


# ------------------------------------------------------- the repository tree
def test_repository_tests_are_wall_clock_clean():
    """Every test file in this repo is free of unwaived wall-clock hazards."""
    hazards = []
    for path in repo_test_files():
        hazards.extend(lint_source(path, path.read_text(encoding="utf-8")))
    assert hazards == [], "\n".join(f"{h.path}:{h.line}: {h.message}" for h in hazards)
