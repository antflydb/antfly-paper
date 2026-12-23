"""Public synthetic checks for the private retained-volume comparison."""

import json
import tempfile
import unittest
from itertools import count
from pathlib import Path

from retained_posting_ab import ARMS, check_response, flags, summarize


class TestRetainedPosting(unittest.TestCase):
    def test_paired_latency_keeps_query_variants_and_run_order(self):
        import retained_posting_ab as ab

        times = [10, 1, 2, 99, 24, 80]
        rows = [[factor * t for t in times] for factor in (4, 2, 4, 8)]
        groups = [[0, 2, 4], [1], [3, 5]]
        for enabled, effect in [((1, 2), -0.5), ((0, 3), 1.0)]:
            self.assertEqual(
                ab._paired_p95(rows, enabled, groups),
                dict(change=effect, ci95=[effect, effect]),
            )
        with self.assertRaises(ValueError):
            ab.paired_latency(None, [{"id": str(i)} for i in range(96)])

    def test_pressure_pairs_keep_setting_direction_and_sample_positions(self):
        from unittest.mock import patch

        import retained_posting_ab as ab

        q = [dict(id=i, question=str(i // 4)) for i in range(408)]
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(
                ab, "summarize_identity", return_value=dict(fixture_rows=1048576)
            ),
            patch.object(ab, "_paired_p95", wraps=ab._paired_p95) as paired,
        ):
            for i, name in enumerate(ab.PRESSURE_ORDER):
                times = [1 if name in ("lsm-posting", "expanded64-posting") else 2] * 96
                for phase in ("first", "repeat", "after_reclaim"):
                    (Path(d) / f"{i}-{phase}-ms.json").write_text(json.dumps(times))
            result = ab.paired_pressure(Path(d), q)
            self.assertEqual(result["questions"], 96)
            self.assertEqual(paired.call_count, 21)
            self.assertEqual(
                [r["after_reclaim"]["change"] for r in result["comparisons"]],
                [-0.5, 0, 0, 0, 0, 0, -0.5],
            )
            with self.assertRaises(ValueError):
                ab.paired_pressure(Path(d), q[:96])

    def test_memory_series_changes_one_limit_at_a_time(self):
        import retained_posting_ab as ab

        names = list(ab.MEMORY_ARMS)
        base, shifted, posting = ab.identity_controls(names, 408)
        self.assertEqual(shifted, dict(base, LSM_RELEASE_MIB=128))
        self.assertEqual(posting, dict(shifted, HOT_POSTING_MIB=320))
        self.assertNotIn("ORDINAL_PARTIAL", base)
        self.assertEqual(
            ab.identity_controls(list(ab.MEMORY_REVERSE), 408), [shifted, base]
        )
        self.assertEqual(
            ab.identity_controls(list(ab.POSTING_REVERSE), 408), [posting, shifted]
        )
        for schedule, limit in [(names[::-1], 408), (names, 96), (names[:2], 408)]:
            with self.assertRaises(ValueError):
                ab.identity_controls(schedule, limit)

    def test_memory_pair_excludes_unreplicated_posting_treatment(self):
        from unittest.mock import patch

        import retained_posting_ab as ab

        queries = [dict(id=i, question=str(i % 90)) for i in range(408)]
        with tempfile.TemporaryDirectory() as path:
            forward, reverse = Path(path) / "one", Path(path) / "two"
            for root, times in [(forward, [4, 2, 90]), (reverse, [1, 2])]:
                root.mkdir()
                for i, ms in enumerate(times):
                    for phase in ["first", "repeat"]:
                        (root / f"{i}-{phase}-ms.json").write_text(
                            json.dumps([ms] * 408)
                        )
            with patch.object(ab, "summarize_identity") as check:
                result = ab.paired_latency(forward, queries, memory_reverse=reverse)
                self.assertEqual(result["first"]["change"], -0.5)
                self.assertEqual(result["repeat"]["ci95"], [-0.5, -0.5])
                self.assertEqual(check.call_count, 2)
                other = ab.paired_latency(forward, queries, posting_reverse=reverse)
                self.assertAlmostEqual(other["first"]["change"], (45 * 0.5) ** 0.5 - 1)
                with self.assertRaises(ValueError):
                    ab.paired_latency(
                        forward,
                        queries,
                        posting_reverse=reverse,
                        memory_reverse=reverse,
                    )

    def test_overlap_series_uses_original_capacity_and_expanded_windows(self):
        import retained_posting_ab as ab

        partial, placement, combined = ab.identity_controls(list(ab.OVERLAP_ARMS), 408)
        self.assertEqual(placement["ORDINAL_EXPAND"], 1)
        self.assertNotIn("ORDINAL_MIB", placement)
        self.assertEqual(combined, dict(partial, ORDINAL_TWO_WAY=1))
        self.assertEqual(combined, dict(placement, ORDINAL_PARTIAL=1))
        with self.assertRaises(ValueError):
            ab.identity_controls(list(ab.OVERLAP_ARMS), 96)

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
                    ordinal_window_lookups=192,
                    ordinal_partial_hits=112,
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
            patch.object(ab.time, "monotonic", side_effect=count()),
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
            if windows:
                matrix = root / "matrix"
                names = list(ab.IDENTITY_ARMS)
                ab.compare(
                    root,
                    root,
                    root,
                    "c" * 64,
                    image,
                    "/dev/vdb",
                    6000,
                    matrix,
                    lambda v: {},
                    limit=96,
                    identity_arms=names,
                )
                rows = ab.summarize_identity(matrix, names, 96)["runs"]
                self.assertEqual([r["config"] for r in rows], names)
                self.assertEqual(rows[-1]["partial"], 24 * 112)
                trial = matrix / "0.json"
                prior = json.loads(trial.read_text())
                self.assertEqual(
                    prior["diagnostic"]["mapping_routes"],
                    {
                        "mixed": dict(
                            probes=24, lookups=24 * 256, hits=24 * 240, partial=24 * 112
                        )
                    },
                )
                for bad in (dict(partial_hits=999999), dict(window_lookups=0)):
                    trial.write_text(
                        json.dumps(
                            dict(prior, diagnostic=dict(prior["diagnostic"], **bad))
                        )
                    )
                    with self.assertRaises(ValueError):
                        ab.summarize_identity(matrix, names, 96)
                trial.write_text(json.dumps(prior))
                with self.assertRaises(ValueError):
                    ab.summarize_identity(matrix, names[::-1], 96)
                with self.assertRaises(ValueError):
                    ab.identity_controls(["bad"], 96)
                with self.assertRaises(ValueError):
                    ab.identity_controls(names, 408)
                full = ab.identity_controls(
                    ["control", "partial", "partial", "control"], 408
                )
                self.assertEqual(full[0], {"HOT_POSTING_MIB": 256})
                self.assertEqual(full[1]["ORDINAL_PARTIAL"], 1)
                order = ab.PRESSURE_ORDER
                arms = ab.identity_controls(order, 96)
                self.assertEqual(arms, arms[::-1])
                for left, right in zip(arms[:7], arms[1:8], strict=True):
                    changed = {
                        k
                        for k in left.keys() | right.keys()
                        if left.get(k) != right.get(k)
                    }
                    self.assertEqual(len(changed), 1)
                self.assertEqual(arms[2], {"HOT_POSTING_MIB": 256})
                self.assertEqual(arms[7], ab.MEMORY_ARMS["expanded64-posting"])
                pressed = root / "pressure"
                ab.compare(
                    root,
                    root,
                    root,
                    "c" * 64,
                    image,
                    "/dev/vdb",
                    6000,
                    pressed,
                    lambda volume: {},
                    limit=96,
                    identity_arms=order,
                    expected_rows=1048576,
                    pressure=lambda cid: dict(before=200, after=110, requested=100),
                )
                report = ab.summarize_identity(pressed, order, 96)
                self.assertEqual(report["fixture_rows"], 1048576)
                self.assertEqual(len(report["runs"]), 16)
                mixed = pressed / "2.json"
                saved = mixed.read_text()
                mixed.write_text(
                    json.dumps(dict(json.loads(saved), fixture_rows=3901463))
                )
                with self.assertRaises(ValueError):
                    ab.summarize_identity(pressed, order, 96)
                mixed.write_text(saved)
                self.assertEqual(report["runs"][0]["reclaimed"], 90)
                self.assertNotIn("paper.pdf#page", json.dumps(report))
                times = pressed / "5-after_reclaim-ms.json"
                times.write_text("[]")
                with self.assertRaises(ValueError):
                    ab.summarize_identity(pressed, order, 96)
                with self.assertRaises(ValueError):
                    ab.check_pressure(dict(before=10, after=10, requested=8))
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
