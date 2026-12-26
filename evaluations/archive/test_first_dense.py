import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import compare
import first_dense
import matched_passage_vm


class FirstDenseTest(unittest.TestCase):
    def test_profile_once_with_authorization(self):
        db = Mock()
        samples = []
        hit = {"_id": "private", "_source": {"page": "a#page=2"}}
        db.query.return_value = {
            "profile": {"dense_search": {"debug": "private", "hbc_search_ns": 200}},
            "hits": {"hits": [hit]},
        }
        q = {"id": "private", "b": [1]}
        self.assertEqual(
            compare.observations(
                db, q, "b", "dense", 100, 20, {"a"}, dense_samples=samples
            ),
            ["a#page=2"],
        )
        self.assertEqual(samples, [{"hbc_search_ns": 200}])
        db.search.assert_not_called()
        db.query.assert_called_once_with(q, [1], "dense", 100, profile=True)
        with self.assertRaisesRegex(ValueError, "ineligible"):
            compare.observations(db, q, "b", "dense", 100, 20, {"b"}, dense_samples=[])

    def test_timing_rejects_profiling(self):
        for serving_memory in (False, True):
            with self.assertRaises(ValueError):
                matched_passage_vm.memory_settings(
                    SimpleNamespace(
                        serving_memory=serving_memory,
                        candidate_timing=True,
                        antfly_dense_candidate=True,
                        first_dense_profile=True,
                    )
                )

    @patch("compare.boundary")
    @patch("compare.score_pages")
    def test_replay_only_profiles_first_dense_pass(self, score, boundary):
        db = Mock()
        db.search.return_value = [("p", "doc#page=1")]
        db.query.return_value = {
            "profile": {"dense_search": {"total_ns": 11, "debug": "private"}},
            "hits": {"hits": [{"_id": "p", "_source": {"page": "doc#page=1"}}]},
        }
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            phase = "after-schema-change"
            args = SimpleNamespace(
                out=p, first_dense_profile=True, serving_memory=True, depth=100, k=20
            )
            compare.replay(
                db,
                "b",
                [dict(id="q", b=[1], phase=phase)],
                args,
                phase,
                {"q": {"eligible": ["doc"]}},
            )
            self.assertEqual(
                json.loads((p / "first-dense-profile.json").read_text()),
                [dict(total_ns=11)],
            )
            self.assertEqual(
                json.loads((p / "b-after-schema-change-dense.json").read_text()),
                {"q": ["doc#page=1"]},
            )
            self.assertEqual(db.query.call_count, 1)
            self.assertEqual(db.search.call_count, 3)

    def test_profile_only_includes_numeric_traversal_and_fetch_costs(self):
        keep = dict(
            hbc_native_leaf_lookup_ns=41,
            hbc_node_cache_lookup_ns=12,
            hbc_leaf_scan_bytes=6400,
            hbc_rerank_vector_physical_bytes=512,
        )
        profile = dict(keep, hbc_approx_top=["private"], search_route="hidden")
        self.assertEqual(
            first_dense.capture({"profile": {"dense_search": profile}}), keep
        )

    def test_residual_reranks_all_requests_and_omits_incomplete_stages(self):
        rows = [dict(hbc_search_ns=0, hbc_rerank_ns=0) for _ in range(20)]
        rows[0].update(
            hbc_search_ns=800000000, hbc_rerank_ns=100000000, constraint_ns=1
        )
        rows[1].update(hbc_search_ns=1200000000)
        report = first_dense.residual_latency(rows, [1.0, 1.1, 0.795, 0.7] + [0.1] * 16)
        self.assertEqual(report["observed"], {"p95_ms": 1000, "at_or_above_target": 3})
        self.assertEqual(
            report["without_stage"]["hbc_search"],
            {
                "p95_ms": 700,
                "at_or_above_target": 1,
                "exceeding_wall_count": 1,
            },
        )
        self.assertEqual(report["without_stage"]["hbc_rerank"]["p95_ms"], 900)
        self.assertNotIn("constraint", report["without_stage"])

    def test_mapping_latency_uses_per_request_ratios_and_retains_unknowns(self):
        rows = [
            dict(ordinal_lookups=100, ordinal_cache_hits=n) for n in (0, 2, 49, 50, 98)
        ]
        rows.extend(
            [
                dict(ordinal_lookups=1000, ordinal_cache_hits=980),
                dict(ordinal_lookups=0, ordinal_cache_hits=0),
                dict(ordinal_lookups=1),
                {},
            ]
        )
        report = first_dense.mapping_latency(
            rows, [1, 0.795, 0.6, 0.5, 0.3, 0.4, 0.15, 0.8, 0.2]
        )
        groups = report["by_hit_percent"]
        self.assertEqual(sum(g["requests"] for g in groups.values()), len(rows))
        self.assertEqual(groups["under_02"]["requests"], 1)
        self.assertEqual(
            groups["02_to_50"], {"requests": 2, "at_or_above_target": 1, "p95_ms": 795}
        )
        self.assertEqual(groups["50_to_98"]["requests"], 1)
        self.assertEqual(groups["98_to_100"]["p95_ms"], 400)
        self.assertEqual(groups["unmeasured"]["requests"], 3)
        self.assertEqual(groups["unmeasured"]["at_or_above_target"], 1)

    def test_tail_uses_same_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            points = [
                dict(total_ns=i * 1000000, ordinal_lookups=2, ordinal_cache_hits=1)
                for i in range(408)
            ]
            points[0]["ordinal_lookups"] = 5
            (root / "b-after-schema-change-dense-seconds.json").write_text(
                json.dumps(list(range(408, 0, -1)))
            )
            samples = root / "first-dense-profile.json"
            samples.write_text(json.dumps(points))
            report = first_dense.summarize(root)
            self.assertEqual(report["slowest"]["requests"], 21)
            self.assertEqual(report["slowest"]["total_ms"]["p50"], 10)
            self.assertEqual(report["slowest"]["mapping_hit_fraction"], 21 / 45)
            self.assertNotIn("db_access_wait_ms", report["all_requests"])
            samples.write_text(json.dumps(points[:-1]))
            with self.assertRaises(ValueError):
                first_dense.summarize(root)
            for bad in (
                {"debug": "private"},
                {"hbc_search_ns": True},
                {"ordinal_lookups": 1, "ordinal_cache_hits": 2},
            ):
                points[0] = bad
                samples.write_text(json.dumps(points))
                with self.assertRaises(ValueError):
                    first_dense.summarize(root)
