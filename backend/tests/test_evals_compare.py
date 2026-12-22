import json
import sys

import pytest

from evals import compare as cmp


def _miss(month, description, got=1, **extra):
    return {"month": month, "description": description, "expected": 2, "got": got, **extra}


def test_a_different_wrong_answer_is_neither_fixed_nor_broken():
    c = cmp.compare([_miss("2026-01", "A", got=1, confidence=0.9)], [_miss("2026-01", "A", got=3, confidence=0.5)])
    assert (c.before, c.after, c.fixed.total(), c.broken.total()) == (1, 1, 0, 0)


def test_counts_what_was_fixed_and_broken_per_repeat():
    c = cmp.compare([_miss("2026-01", "A")] * 3, [_miss("2026-01", "A"), _miss("2026-01", "B")])
    assert (c.before, c.after, c.fixed.total(), c.broken.total()) == (3, 2, 2, 1)


def test_the_report_counts_held_out_months_apart(tmp_path, monkeypatch, capsys):
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    old.write_text(json.dumps([_miss("2026-08", "A"), _miss("2026-09", "B")]))
    new.write_text(json.dumps([_miss("2026-09", "B"), _miss("2026-09", "C")]))
    monkeypatch.setattr(sys, "argv", ["compare", str(old), str(new), "--held-out", "2026-09"])
    cmp.main()
    out = capsys.readouterr().out
    assert "Worked on: 1 misses -> 0 (fixed 1, broke 0)" in out
    assert "Held out: 1 misses -> 2 (fixed 0, broke 1)" in out


def test_a_run_whose_calls_failed_is_refused(tmp_path):
    failed = [_miss("2026-01", x, got=None) for x in "AB"] + [_miss("2026-01", "C")]
    with pytest.raises(SystemExit, match="2 of 3 misses have no answer"):
        cmp.check_answered(tmp_path / "x.json", failed)
    cmp.check_answered(tmp_path / "x.json", [_miss("2026-01", "A"), *failed[1:]])
