#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate the README "Measured results" table from `benchmarks/measured.json`.

The JSON is the single editing point for measured numbers (each row carries
its date and evidence). This script renders the markdown table between the
`<!-- measured:begin -->` / `<!-- measured:end -->` markers in README.md, so
numbers in the README are generated, never hand-typed.

    python scripts/gen_measured_table.py           # rewrite README.md
    python scripts/gen_measured_table.py --check   # CI: fail if out of sync

A row whose result says NOT MEASURED / not yet verified / n/a is fine — the
table is honest about what has not been run; a hand-typed number is not.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_DATA = REPO / "benchmarks" / "measured.json"
DEFAULT_README = REPO / "README.md"

BEGIN = "<!-- measured:begin -->"
END = "<!-- measured:end -->"
HEADER = "| What | Result | Date | Evidence |\n|---|---|---|---|"
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def render_table(rows: list) -> str:
    lines = [HEADER]
    for row in rows:
        for key in ("what", "result", "date", "evidence"):
            if not str(row.get(key, "")).strip():
                raise SystemExit(f"measured.json row missing {key!r}: {row}")
            if "|" in str(row[key]):
                raise SystemExit(f"measured.json {key!r} contains '|': {row}")
        date = str(row["date"])
        if date != "—" and not ISO_DATE.match(date):
            raise SystemExit(f"measured.json date not ISO or '—': {row}")
        lines.append(f"| {row['what']} | {row['result']} | {row['date']} | {row['evidence']} |")
    return "\n".join(lines)


def render_section(rows: list) -> str:
    return f"{BEGIN}\n{render_table(rows)}\n{END}"


def splice(readme_text: str, section: str) -> str:
    pattern = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.DOTALL)
    if not pattern.search(readme_text):
        raise SystemExit(f"README.md is missing the {BEGIN} / {END} markers")
    return pattern.sub(lambda _m: section, readme_text, count=1)


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true",
                        help="exit 1 if README.md is out of sync with measured.json")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--readme", type=Path, default=DEFAULT_README)
    args = parser.parse_args(argv)

    rows = json.loads(args.data.read_text(encoding="utf-8"))["rows"]
    section = render_section(rows)
    current = args.readme.read_text(encoding="utf-8")
    updated = splice(current, section)

    if args.check:
        if current != updated:
            print(f"{args.readme} is out of sync with {args.data} — "
                  "run `python scripts/gen_measured_table.py`", file=sys.stderr)
            return 1
        print(f"measured table in sync ({len(rows)} rows)")
        return 0

    if current != updated:
        args.readme.write_text(updated, encoding="utf-8")
        print(f"{args.readme} updated ({len(rows)} rows)")
    else:
        print(f"{args.readme} already in sync ({len(rows)} rows)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
