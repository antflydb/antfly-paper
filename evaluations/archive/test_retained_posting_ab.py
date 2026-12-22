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

    def test_ordinal_pair_uses_one_binary_and_only_changes_one_flag(self):
        self._comparison(False)

    def test_windows_change_only_after_ranges_and_keep_profile_totals(self):
        self._comparison(True)

    def _comparison(self, windows):
        from unittest.mock import Mock, patch

        import retained_posting_ab as ab

        normal, enabled = [ab.flags(True, False, a) for a in (False, True)]
        self.assertEqual(normal[:-1], enabled[:-1])
        self.assertEqual(normal[-1], "ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_RANGES=0")
        self.assertEqual(enabled[-1], "ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_RANGES=1")
        self.assertNotIn(normal[-1], ab.flags(True, False))
        queries = [
            dict(
                id=str(i),
                question=f"example {i // 5}",
                phase="after-schema-change",
                b=[1, 2],
            )
            for i in range(408)
        ]
        expected = {q["id"]: ["paper.pdf#page=9"] for q in queries}
        gold = {
            k: dict(eligible=["paper.pdf"], pages=["paper.pdf#page=9"])
            for k in expected
        }
        db = Mock()
        db.search.return_value = [("one", "paper.pdf#page=9")]
        db.query.return_value = dict(
            hits=dict(hits=[{"_id": "one", "_source": {"page": "paper.pdf#page=9"}}]),
            profile=dict(
                dense_search=dict(
                    search_route="hbc_snapshot",
                    constraint_ordinals_ns=2_000_000,
                    ordinal_lookups=256,
                    ordinal_cache_hits=240,
                )
            ),
        )
        image = "sha256:" + "b" * 64
        switches = []

        def docker(*args):
            if args[0] == "run":
                self.assertIn(image, args)
                if windows:
                    self.assertFalse(any("ORDINAL_RANGES" in field for field in args))
                switches.extend(
                    [
                        x[-1]
                        for x in args
                        if x.startswith("ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_")
                    ]
                )
                return "cid"
            if args[0] == "inspect":
                return image if args[2] == "{{.Image}}" else "0"
            if args[0] == "port":
                return "127.0.0.1:4200"
            if args[0] == "exec":
                return "1:0 riops=6000"
            return ""

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(ab, "docker", side_effect=docker),
            patch.object(ab, "open_subject", return_value=db),
            patch.object(ab, "stats", return_value={}),
            patch.object(ab, "counters", return_value={}),
            patch("lifecycle.counters", return_value={}),
            patch("lifecycle.difference", return_value={}),
            patch.object(
                ab, "difference", return_value=dict(read_ops=9, read_bytes=100)
            ),
            patch.object(ab, "snapshot", return_value={}),
            patch.object(ab.time, "monotonic", side_effect=range(20000)),
        ):
            root = Path(folder)
            for name, obj in (
                ("queries.json", queries),
                ("judgments.json", gold),
                ("b-after-schema-change-dense.json", expected),
            ):
                (root / name).write_text(json.dumps(obj))
            out = root / "output"
            ab.compare(
                root,
                root,
                root,
                "c" * 64,
                image,
                "/dev/vdb",
                6000,
                out,
                lambda v: {},
                limit=408,
                ordinal_ab=not windows,
                window_ab=windows,
                check_effort=windows,
            )
            self.assertEqual(switches, list("1001" if windows else "0110"))
            info = ab.summarize_ordinals(out, windows=windows)
            self.assertEqual(len(info["runs"]), 4)
            self.assertEqual(db.search.call_count, 4 * (1 + 2 * 408))
            self.assertEqual(db.query.call_count, 4 * 24 + (816 if windows else 0))
            if windows:
                self.assertEqual(info["runs"][0]["ordinal_lookups"], 24 * 256)
                self.assertEqual(info["runs"][0]["ordinal_cache_hits"], 24 * 240)
                self.assertTrue((out / "effort-summary.json").is_file())
                with self.assertRaises(ValueError):
                    ab.summarize_ordinals(out)
            self.assertEqual(info["runs"][0]["diagnostic"]["ordinal_p95_ms"], 2)
            self.assertNotIn("paper.pdf#page", json.dumps(info))
            p = out / "2.json"
            original = json.loads(p.read_text())
            p.write_text(json.dumps(dict(original, ordinal=False)))
            with self.assertRaises(ValueError):
                ab.summarize_ordinals(out, windows=windows)
            if windows:
                for change in (dict(ordinal_cache_hits=999999), dict(counter_probes=0)):
                    p.write_text(
                        json.dumps(
                            dict(
                                original,
                                diagnostic=dict(original["diagnostic"], **change),
                            )
                        )
                    )
                    with self.assertRaises(ValueError):
                        ab.summarize_ordinals(out, windows=True)
            p.write_text(json.dumps(original))
            (out / "2-repeat-ms.json").write_text("[]")
            with self.assertRaises(ValueError):
                ab.summarize_ordinals(out, windows=windows)
