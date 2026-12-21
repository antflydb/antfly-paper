"""Public synthetic checks for the private retained-volume comparison."""

import json
import tempfile
import unittest
from pathlib import Path

from retained_posting_ab import ARMS, check_response, flags, summarize


class TestRetainedPosting(unittest.TestCase):
    def test_full_scope_and_order(self):
        gold = {"q": {"eligible": ["source"]}}
        saved = {"q": ["source#page=1", "source#page=2"]}
        hits = [(str(i), "source#page=" + str(i)) for i in (1, 2)]
        q = {"id": "q"}
        check_response(q, hits, gold, saved)
        for bad in (
            [],
            hits[::-1],
            hits + [hits[0]],
            hits + [("other", "private#page=1")],
            hits + [(str(i), "source#page=1") for i in range(3, 102)],
        ):
            with self.assertRaises(ValueError):
                check_response(q, bad, gold, saved)

    def test_both_directions_cover_all_controls(self):
        self.assertEqual(ARMS[:4], ARMS[4:][::-1])
        self.assertEqual(len({tuple(flags(*pair)) for pair in ARMS}), 4)
        self.assertTrue(flags(False, True)[1].endswith("=0"))
        self.assertTrue(flags(False, True)[3].endswith("=1"))

    def test_only_matched_complete_runs(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            f = root / "phase.json"
            f.write_text('{"phase":"first"}')
            with self.assertRaises(ValueError):
                summarize(root)
            f.write_text('{"phase":"complete","arms":8}')
            row = dict(
                count=48,
                p50_ms=15,
                p95_ms=20,
                max_ms=30,
                io=dict(read_ops=8, read_bytes=300),
            )
            for i, (refill, sample) in enumerate(ARMS):
                rec = dict(
                    arm=i,
                    refill=refill,
                    sample=sample,
                    first=row,
                    repeat=row,
                    after_reclaim=row,
                    pressure=dict(before=100, after=60, requested=40),
                )
                last = root / f"{i}.json"
                last.write_text(json.dumps(rec))
            self.assertEqual(8, len(summarize(root)["runs"]))
            for change in [
                dict(arm=1),
                dict(pressure=dict(before=80, after=80, requested=30)),
                dict(first=dict(row, count=47)),
                dict(repeat=dict(row, p95_ms=40)),
            ]:
                last.write_text(json.dumps(dict(rec, **change)))
                with self.assertRaises(ValueError):
                    summarize(root)
