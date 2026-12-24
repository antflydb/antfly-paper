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
