"""Compare two runs' misses files: what a change fixed and what it broke.

Usage (from backend/):
    uv run python -m evals.compare evals/out/<before>.json evals/out/<after>.json --held-out 2026-09

Both runs must cover the same months with the same --repeat. Months from --held-out on are
counted apart: a fix is worked out on the earlier ones and judged on these.
"""

import argparse
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

# What the model answered. Everything else in a miss says which row it is.
ANSWER = ("got", "confidence", "flagged", "by", "problem")


@dataclass
class Change:
    before: int = 0
    after: int = 0
    fixed: Counter[str] = field(default_factory=Counter)
    broken: Counter[str] = field(default_factory=Counter)


def _rows(misses: list[dict]) -> Counter[str]:
    return Counter(
        json.dumps({k: v for k, v in m.items() if k not in ANSWER}, sort_keys=True) for m in misses
    )


def compare(before: list[dict], after: list[dict]) -> Change:
    old, new = _rows(before), _rows(after)
    return Change(old.total(), new.total(), fixed=old - new, broken=new - old)


def check_answered(name: Path, misses: list[dict]) -> None:
    """Refuse a run whose model calls failed: its unanswered rows would read as a big change."""
    blank = sum("got" in m and m["got"] is None and m.get("problem") != "missed" for m in misses)
    if misses and blank > len(misses) / 2:
        raise SystemExit(f"{name}: {blank} of {len(misses)} misses have no answer. Did its model calls fail?")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("--held-out", required=True, help="first held-out month, YYYY-MM")
    args = parser.parse_args()
    before, after = (json.loads(p.read_text()) for p in (args.before, args.after))
    check_answered(args.before, before)
    check_answered(args.after, after)
    for name, held_out in (("Worked on", False), ("Held out", True)):
        old, new = (
            [m for m in misses if (m["month"] >= args.held_out) == held_out] for misses in (before, after)
        )
        c = compare(old, new)
        print(f"\n{name}: {c.before} misses -> {c.after} "
              f"(fixed {c.fixed.total()}, broke {c.broken.total()})")
        for label, rows in (("fixed", c.fixed), ("broke", c.broken)):
            for row, n in rows.most_common():
                print(f"  {label} x{n} {row}")


if __name__ == "__main__":
    main()
