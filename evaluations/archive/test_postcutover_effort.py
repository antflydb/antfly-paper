import hashlib
import json
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import compare
from dense_passage_groups import eligible_counts, group_latency
from engines import Antfly, ApiKey, TenantTables
from postcutover_effort import EFFORTS, run_diagnostic, select, split


def workload():
    queries = [
        dict(
            id=f"{a}.{b}",
            question=f"Question {a}",
            b=[a, b],
            phase="after-schema-change",
            tenant="public",
        )
        for a in range(10)
        for b in range(2)
    ]
    gold = {
        q["id"]: {"eligible": ["ok.pdf"], "pages": ["ok.pdf#page=1"]} for q in queries
    }
    return queries, gold


class TestPostCutover(unittest.TestCase):
    def test_eligible_rows_counted_once_per_view(self):
        shards = {hashlib.sha256(b"d.pdf").hexdigest(): {"chunks": 3, "b_rows": 9}}
        counts = eligible_counts(
            [{"id": 1}], {1: {"eligible": ["d.pdf", "d.pdf"]}}, shards
        )
        self.assertEqual(counts, [3])
        result = group_latency([3, 3, 1], [1, 4, 2], 9)
        self.assertEqual(result[3]["p95_ms"], 4)
        self.assertEqual(result[3]["tail_count"], 1)
        self.assertEqual(result[1]["tail_count"], 0)
        with self.assertRaises(ValueError):
            group_latency(counts, [0, 1], 9)

    @patch.dict("os.environ", {"ARCHIVE_ANTFLY_AUTH": "mock"})
    def test_physical_partition_keeps_rows_batch_width_and_reader_policies(self):
        parts = TenantTables("http://localhost", "b", "write", access="api_key")
        docs = [
            dict(
                id=str(i),
                body="t",
                page="p",
                b=[i],
                views={"archive": {"review_band": 2}, "audit": {}},
            )
            for i in range(5)
        ]
        expected = []
        insert = SimpleNamespace(insert=expected.extend)
        compare.load(insert, None, "b", True, batch_size=3, live_rows=docs)
        by_table = defaultdict(list)

        def call(url, method, body=None, auth=None):
            if url.endswith("/api-keys"):
                return {"key_id": url.split("/")[-2], "key_secret": "test"}
            if method == "GET":
                return {"status": {"total_indexed": len(by_table[url.split("/")[-3]])}}
            if url.endswith("/batch"):
                batch = json.loads(body)
                self.assertEqual(batch["sync_level"], "write")
                name = url.split("/")[-2]
                for key, row in batch["inserts"].items():
                    self.assertEqual(name, "b" + row["tenant"])
                    by_table[name].append((key, row["body"], row["_embeddings"]["vec"]))
                return {"status": "committed"}
            if "row-filters/" in url:
                self.assertTrue(url.endswith("/b" + body["term"]["tenant"]))
            if url.endswith("/query"):
                return {"responses": [{"status": 200, "hits": {"hits": []}}]}
            return {"schema": {"version": 1}}

        with patch("engines.call", side_effect=call) as api:
            parts.create(1, evolved=True)
            progress = []
            compare.load(
                parts,
                None,
                "b",
                True,
                live_rows=docs,
                batch_size=3,
                progress=progress.append,
            )
            self.assertEqual(progress, [3, 6, 9, 11, 13, 15])
            self.assertEqual(parts.acknowledged, dict.fromkeys(parts.tenants, 5))
            self.assertEqual(
                sorted(sum(by_table.values(), [])),
                sorted((r["id"], r["body"], r["vec"]) for r in expected),
            )
            parts.base = "http://localhost:5678"
            self.assertEqual(
                parts.indexed_counts(), {"vec": 15, "full_text_index_v1": 15}
            )
            parts.query(dict(tenant="public"), [1], "dense", 100)
            url, _, body, key = api.call_args.args
            self.assertTrue(url.startswith(parts.base + "/"))
            self.assertEqual(body["table"], "bpublic")
            self.assertIs(key, parts.readers["public"])
            with self.assertRaises(ValueError):
                parts.insert(expected[:3])
            by_table["bpublic"].append(None)
            with self.assertRaises(ValueError):
                parts.indexed_counts()

    def test_groups_remain_whole(self):
        queries, _ = workload()
        a, b = split(queries)
        self.assertEqual([len(a), len(b)], [4, 16])
        self.assertFalse({q["question"] for q in a} & {q["question"] for q in b})
        self.assertEqual(split(queries[::-1]), (a[::-1], b[::-1]))

    def test_picks_two_operating_points(self):
        def row(quality, p95):
            return dict(recall=quality, p95_ms=p95)

        self.assertEqual(
            select(
                {
                    50: row(0.26, 2400),
                    46: row(0.259, 1400),
                    40: row(0.24, 700),
                    20: row(0.12, 100),
                }
            ),
            [50, 46, 40],
        )
        self.assertEqual(
            select({50: row(0.26, 2400), 46: row(0.258, 600), 40: row(0.23, 500)}),
            [50, 46],
        )

    def test_same_policy_projection_and_default(self):
        with patch.dict("os.environ", {"ARCHIVE_ANTFLY_AUTH": "mock"}):
            db = Antfly("http://localhost", "b", access="api_key")
        key = ApiKey("id", "test")
        db.readers["archive"] = key
        q = {"tenant": "archive", "filter": {"field": "retention_years", "equals": 10}}
        with patch(
            "engines.call", return_value={"responses": [{"status": 200}]}
        ) as call:
            db.query(q, [1.0], "dense", 100)
            db.query(q, [1.0], "dense", 100, effort=0.4)
            a, b = [c.args for c in call.call_args_list]
            self.assertNotIn("search_effort", a[2])
            self.assertEqual(dict(a[2], search_effort=0.4), b[2])
            self.assertEqual(b[2]["fields"], ["page"])
            self.assertEqual(b[2]["filter_query"]["field"], "retention_years")
            self.assertIs(b[3], key)
            db.query(q, [1.0], "dense", 100, ids_only=True)
            self.assertEqual(call.call_args.args[2], dict(a[2], fields=[]))
            with self.assertRaises(ValueError):
                db.query(q, [1.0], "dense", 100, effort=1.1)

    @patch("lifecycle.counters", return_value={"peak_bytes": 1024})
    def test_sweep_and_rejection(self, _):
        queries, gold = workload()

        class Fake:
            extra = "ok.pdf#page=2"

            def query(self, q, vector, mode, depth, **opts):
                return {
                    "hits": {
                        "hits": [
                            {"_id": "1", "_source": {"page": "ok.pdf#page=1"}},
                            {"_id": "2", "_source": {"page": self.extra}},
                        ]
                    },
                    "profile": {"dense_search": {"resolved_search_width": 42}},
                }

        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(
                out=Path(tmp), restart_container="synthetic", depth=100, k=1
            )
            db = Fake()
            run_diagnostic(db, queries, gold, args, compare.observations)
            out = Path(tmp) / "effort"
            repeats = json.loads((out / "repeats.json").read_text())
            self.assertEqual(len(repeats), 3)
            for repeat in repeats:
                self.assertEqual(repeat["ordered_page_matches"], 20)
                self.assertEqual(repeat["by_filter"]["tenant"]["count"], 20)
            pairs = json.loads((out / "projection.json").read_text())
            self.assertEqual(
                [r["ids_only"] for r in pairs[:4]], [False, True, True, False]
            )
            selection = json.loads((out / "selection.json").read_text())
            self.assertEqual(len(selection["calibration"]), len(EFFORTS))
            serial = json.loads((out / "serial.json").read_text())
            self.assertEqual(set(serial), set(map(str, selection["finalists"])))
            self.assertTrue(
                all(s["ordered_page_matches"] == 20 for s in serial.values())
            )
            for v in json.loads((out / "result.json").read_text()).values():
                self.assertEqual(v["heldout"]["count"], 16)
                self.assertEqual(v["all_queries"]["count"], 20)
                self.assertEqual(v["all_queries"]["recall"], 1.0)
            db.extra = "foreign.pdf#page=1"
            args.out = Path(tmp) / "bad"
            args.out.mkdir()
            with self.assertRaisesRegex(ValueError, "ineligible"):
                run_diagnostic(db, queries, gold, args, compare.observations)
            self.assertFalse((args.out / "effort/result.json").exists())
