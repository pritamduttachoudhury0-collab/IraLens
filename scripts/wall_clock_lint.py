#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The wall-clock lint (M0): no test may couple the live clock to a fixed date.

A test that compares a *live* clock (``date.today()``, ``datetime.now()``,
``ranking.today_utc()`` …) against a *hardcoded* date is a time bomb: it passes
the day it is written and fails later, silently, with no code change. The 2026
news-ranking failure was exactly this shape (a hardcoded publication date aged
past the freshness half-life), so the class is now linted away.

Two rules, both AST-based and deterministic:

**Rule A — live clock vs hardcoded date.** Any comparison (``==``, ``<``,
``in``, ``is`` …) with a live-clock call on one side and a hardcoded date
literal on the other is an error. This fires even far from "now", because the
comparison itself is the bug.

**Rule B — rolling-window fixture dates in clock-dependent tests.** A test
*function* that calls a clock-dependent surface (``x.search(...)``,
``freshness(...)``, ``today_utc()``) must not embed hardcoded dates within
``[today-730d, today+365d]``. Such dates decay as the wall clock moves — the
exact time-bomb shape. Use dynamic dates (``date.today() - timedelta(days=1)``),
an explicitly frozen clock passed as ``today=``/``now=``, or waive with a
reason. Dates long outside the window (``2020-01-01``) are stable and fine.

Waiving a site: append ``# wall-clock-ok: <why this cannot decay>`` to the
flagged line. A waiver without a reason is not a waiver.

    python scripts/wall_clock_lint.py            # lint tests/ (exit 1 on hazards)
    python scripts/wall_clock_lint.py --json     # machine-readable findings

Scope is the repository's test tree: that is where decaying expectations do
damage. The sweep that accompanied this lint reviewed every hardcoded date in
tests/ (22 files); sites that are deterministic (pure parsers, explicit filter
arguments, single-hit verification) stay, sites that could decay were made
dynamic or frozen.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

REPO = Path(__file__).resolve().parent.parent

#: Live-clock call names: attr calls on clock modules (``date.today``,
#: ``datetime.now`` …) and the project's own clock helpers (``today_utc``).
#: The receiver must be a clock-ish module — ``FakeClock().now()`` is a
#: *frozen* clock and asserting against it is fine.
_LIVE_ATTRS = {"today", "now", "utcnow"}
_LIVE_ROOTS = {"date", "datetime", "time", "_dt"}
_LIVE_NAMES = {"today_utc", "_today_utc", "now_utc"}

#: ``20xx-xx-xx``-shaped string constants (the ISO-prefix form is enough).
_ISO_RE = re.compile(r"^(20\d{2})-(\d{2})-(\d{2})")

#: Clock-dependent surfaces: a ``.search(...)`` call in the function, or the
#: scoring helpers that read the clock internally. ``re.search`` is a regex,
#: not a search engine.
_CLOCK_ATTRS = {"search"}
_CLOCK_NON_ENGINES = {"re", "regex", "pat", "pattern"}
_CLOCK_NAMES = {"freshness", "today_utc", "_today_utc"}

#: Rolling window: hardcoded dates inside this range decay as the clock moves.
_PAST_DAYS = 730
_FUTURE_DAYS = 365

_WAIVER_RE = re.compile(r"#\s*wall-clock-ok\s*:\s*(\S.*)$")


@dataclass
class Hazard:
    path: Path
    line: int
    rule: str          # "A" | "B"
    message: str
    source: str

    def as_dict(self) -> dict:
        return {"path": str(self.path), "line": self.line, "rule": self.rule,
                "message": self.message, "source": self.source.strip()}


# ------------------------------------------------------------------ literals
def _const_str(node: ast.AST) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _date_from_literal(node: ast.AST) -> Optional[date]:
    """The date a hardcoded literal pins, if this node is one."""
    text = _const_str(node)
    if text:
        match = _ISO_RE.match(text)
        if match:
            try:
                return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                return None
        return None
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name in ("date", "datetime") and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, int) and first.value >= 2000:
                args = [a.value for a in node.args[:3]
                        if isinstance(a, ast.Constant) and isinstance(a.value, int)]
                try:
                    if len(args) == 3:
                        return date(args[0], args[1], args[2])
                    return date(args[0], 1, 1)
                except ValueError:
                    return None
    return None


def _receiver_root(node: ast.AST) -> str:
    """The root name of an attribute chain (``datetime.datetime.now`` -> datetime)."""
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


def _is_live_clock(node: ast.AST) -> bool:
    """True for a call that reads the wall clock right now."""
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in _LIVE_NAMES
        if isinstance(func, ast.Attribute):
            return func.attr in _LIVE_ATTRS and _receiver_root(func.value) in _LIVE_ROOTS
    return False


def _call_is_clock_dependent(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr in _CLOCK_ATTRS and _receiver_root(func.value) not in _CLOCK_NON_ENGINES
    if isinstance(func, ast.Name):
        return func.id in _CLOCK_NAMES
    return False


# ----------------------------------------------------------------- the lint
def lint_source(path: Path, text: str, *, today: Optional[date] = None) -> List[Hazard]:
    """Lint one file's source. ``today`` is injectable for self-tests."""
    today = today or date.today()
    window = (today - timedelta(days=_PAST_DAYS), today + timedelta(days=_FUTURE_DAYS))
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        return [Hazard(path, exc.lineno or 1, "A",
                       f"cannot parse for wall-clock lint: {exc.msg}", "")]
    lines = text.splitlines()
    hazards: List[Hazard] = []

    def waived(lineno: int) -> bool:
        if not 1 <= lineno <= len(lines):
            return False
        match = _WAIVER_RE.search(lines[lineno - 1])
        return bool(match and match.group(1).strip())

    def flag(lineno: int, rule: str, message: str) -> None:
        if waived(lineno):
            return
        hazards.append(Hazard(path, lineno, rule, message,
                              lines[lineno - 1] if 1 <= lineno <= len(lines) else ""))

    # Rule A: a comparison with a live clock on one side and a fixed date on
    # the other. The comparison IS the bug, whatever the window. Variables
    # bound to a live-clock call count as clocks too (``got = datetime.now()``
    # then ``assert got == date(...)``).
    clock_names: set = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(_is_live_clock(child)
                                                for child in ast.walk(node.value)
                                                if isinstance(child, ast.Call)):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    clock_names.add(target.id)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        sides = [node.left] + list(node.comparators)
        clocked = False
        for side in sides:
            for child in ast.walk(side):
                if isinstance(child, ast.Call) and _is_live_clock(child):
                    clocked = True
                elif isinstance(child, ast.Name) and child.id in clock_names:
                    clocked = True
        if not clocked:
            continue
        for side in sides:
            for child in ast.walk(side):
                if _date_from_literal(child) is not None:
                    flag(child.lineno, "A",
                         "test compares a live clock against a hardcoded date; "
                         "freeze the clock (pass today=/now= or monkeypatch it) "
                         "or compute the date from the live clock")
                    break

    # Rule B: hardcoded, window-rolling dates inside clock-dependent test
    # functions. These decay as the wall clock moves. Dates that *are* the
    # frozen clock (explicit `now=`/`today=` injections, a `freshness(published,
    # now)` call whose `now` is fixed) are exempt: they cannot decay.
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body_nodes = [child for stmt in node.body for child in ast.walk(stmt)]
        if not any(isinstance(child, ast.Call) and _call_is_clock_dependent(child)
                   for child in body_nodes):
            continue

        frozen_names: set = set()
        for child in body_nodes:
            if isinstance(child, ast.Assign) and _date_from_literal(child.value) is not None:
                for target in child.targets:
                    if isinstance(target, ast.Name):
                        frozen_names.add((target.id, child.lineno))

        def _is_frozen_clock_expr(expr: ast.AST, frozen: set) -> bool:
            if _date_from_literal(expr) is not None:
                return True
            return isinstance(expr, ast.Name) and any(n == expr.id for n, _ in frozen)

        exempt_lines: set = set()
        for child in body_nodes:
            if not isinstance(child, ast.Call):
                continue
            func = child.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            if name == "freshness" and len(child.args) >= 2 and _is_frozen_clock_expr(child.args[1], frozen_names):
                # The call pins `now` itself; every literal inside it is stable.
                exempt_lines.update(inner.lineno for inner in ast.walk(child)
                                    if _date_from_literal(inner) is not None)
            if name in ("detect_news_intent", "freshness"):
                for kw in child.keywords:
                    if kw.arg in ("today", "now") and _is_frozen_clock_expr(kw.value, frozen_names):
                        exempt_lines.update(inner.lineno for inner in ast.walk(kw.value)
                                            if _date_from_literal(inner) is not None)
        for frozen_name, lineno in frozen_names:
            if any(isinstance(child, ast.Call) and
                   ((getattr(child.func, "attr", "") == "freshness" or
                     getattr(child.func, "id", "") == "freshness") and len(child.args) >= 2 and
                    isinstance(child.args[1], ast.Name) and child.args[1].id == frozen_name)
                   for child in body_nodes):
                exempt_lines.add(lineno)

        for child in body_nodes:
            when = _date_from_literal(child)
            if when is None or child.lineno in exempt_lines:
                continue
            if window[0] <= when <= window[1]:
                flag(child.lineno, "B",
                     f"hardcoded date {when.isoformat()} is inside the rolling "
                     f"window ({window[0].isoformat()}..{window[1].isoformat()}) of a "
                     "clock-dependent test; use dynamic dates or a frozen clock")
    return hazards


def lint_paths(paths: Iterable[Path], *, today: Optional[date] = None) -> List[Hazard]:
    hazards: List[Hazard] = []
    for path in sorted(paths):
        if path.suffix != ".py" or not path.is_file():
            continue
        hazards.extend(lint_source(path, path.read_text(encoding="utf-8"), today=today))
    return hazards


def repo_test_files(repo: Path = REPO) -> List[Path]:
    return [p for p in (repo / "tests").rglob("*.py") if p.is_file()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path,
                        help="files/dirs to lint (default: tests/)")
    parser.add_argument("--json", action="store_true", help="machine-readable findings")
    args = parser.parse_args(argv)

    targets: List[Path] = []
    for raw in args.paths or [REPO / "tests"]:
        raw = raw if raw.is_absolute() else REPO / raw
        targets.extend(p for p in ([raw] if raw.is_file() else raw.rglob("*.py")) if p.is_file())

    hazards = lint_paths(targets)
    if args.json:
        print(json.dumps([h.as_dict() for h in hazards], indent=2))
    else:
        for hazard in hazards:
            print(f"{hazard.path}:{hazard.line}: rule {hazard.rule}: {hazard.message}")
            if hazard.source.strip():
                print(f"    {hazard.source.strip()}")
        if hazards:
            print(f"\n{len(hazards)} wall-clock hazard(s). Fix with dynamic dates or a "
                  "frozen clock, or waive with '# wall-clock-ok: <reason>'.")
        else:
            print(f"wall-clock lint: clean ({len(targets)} files)")
    return 1 if hazards else 0


if __name__ == "__main__":
    raise SystemExit(main())
