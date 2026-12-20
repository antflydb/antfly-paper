import os
import unittest
import uuid

from compare import load
from matched_passage_vm import check_cap


class ProtocolTests(unittest.TestCase):
    def test_write_sample_coverage(self):
        from matched_passage_report import write_latency

        r = dict(
            write_samples_seconds=[0.3, 0.1, 0.2],
            model_metrics=dict(write_batches=3, write_call_seconds=0.6),
        )
        self.assertEqual(write_latency(r)["p50"], 200)
        r["write_samples_seconds"].pop()
        with self.assertRaises(ValueError):
            write_latency(r)

    def test_filesystem_high_water_mark(self):
        from unittest.mock import Mock, patch

        from trial_storage import monitor

        stop = Mock()
        stop.wait.side_effect = [False, False, True]
        with patch(
            "trial_storage.subprocess.check_output",
            side_effect=[b"dev 100 10", b"dev 100 25", b"dev 100 15"],
        ):
            self.assertEqual(
                monitor("cid", "/data", stop),
                dict(sampled_peak_filesystem_growth_bytes=15 * 1024, sample_count=3),
            )

    def test_resource_delta_uses_only_capped_device(self):
        from matched_passage_report import resource_metrics

        def snapshot(i):
            return {
                "io_stat": f"1:0 rbytes=6789\n253:16 rbytes={i} wbytes=3 rios=2 wios=1",
                "memory_peak_bytes": 53,
            }

        window = {"before_baseline": snapshot(20), "after_cutover": snapshot(26)}
        self.assertEqual(resource_metrics(window, "253:16")["rbytes"], 6)
        with self.assertRaises(ValueError):
            resource_metrics(window, "253:17")
        window["after_cutover"] = snapshot(18)
        with self.assertRaises(ValueError):
            resource_metrics(window, "253:16")

    def test_arrivals_separate_drops_from_failures(self):
        from matched_passage_report import summarize_reads

        rows = [
            dict(slot=0, arrival=0, completed=0.1, hit_count=1, ineligible=0),
            dict(slot=1, arrival=0.5, error="load generator at concurrency limit"),
            dict(slot=2, arrival=1, error="database error"),
        ]
        counts = summarize_reads(rows, 3)
        self.assertEqual(
            (counts["completed"], counts["dropped"], counts["errors"]), (1, 1, 1)
        )
        self.assertEqual(counts["latency_ms"]["p95"], 100)
        with self.assertRaises(ValueError):
            summarize_reads(rows[:2] + rows[:1], 3)
        with self.assertRaises(ValueError):
            summarize_reads(rows[:2], 3)

    def test_cap_on_verified_backing_device(self):
        cap = "253:16 rbps=max riops=6000 wiops=max"
        check_cap(cap, "253:16", 6000)
        for device, rate in [("253:1", 6000), ("253:16", 600), ("253:17", 6000)]:
            with self.assertRaises(RuntimeError):
                check_cap(cap, device, rate)

    def test_prefix_stops_inside_a_tenant_expansion(self):
        class Sink:
            def __init__(self):
                self.batches = []

            def insert(self, rows):
                self.batches.append([r["tenant"] for r in rows])

        sink = Sink()
        progress = []
        rows = (
            dict(
                id=str(i), body="", page="p", b=[1], views={"audit": {}, "archive": {}}
            )
            for i in range(10)
        )
        self.assertEqual(
            load(
                sink,
                None,
                "b",
                True,
                live_rows=rows,
                batch_size=4,
                row_limit=5,
                progress=progress.append,
            ),
            5,
        )
        self.assertEqual(
            sink.batches, [["audit", "archive", "public", "audit"], ["archive"]]
        )
        self.assertEqual(progress, [4, 5])


@unittest.skipUnless(
    os.getenv("OFFICEQA_TEST_PARTITION_PG"), "requires a disposable pgvector database"
)
class MigrationTest(unittest.TestCase):
    def test_publisher_refresh(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        import compare
        from compare_receipts import audit
        from miniature import build

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            out = root / "out"
            build(source)
            with patch(
                "sys.argv",
                [
                    "compare.py",
                    "postgres",
                    "--endpoint",
                    os.environ["OFFICEQA_TEST_PARTITION_PG"],
                    "--corpus",
                    str(source),
                    "--workload",
                    str(source),
                    "--out",
                    str(out),
                    "--retrieval-only",
                    "--pg-any-lexeme",
                ],
            ):
                self.assertEqual(compare.main(), 0)
            self.assertFalse((out / "result.json").exists())
            report = audit(source, [("postgres", out)], 20)
            self.assertEqual(report["variants"], 2)
            subject = report["subjects"]["postgres"]
            self.assertGreater(subject["load_seconds"]["total_to_indexed_count"], 0)
            self.assertEqual(
                subject["sequential_ms"]["dense"]["p95"],
                subject["sequential_p95_ms"]["dense"],
            )
            self.assertIsNone(subject["storage"])
            (out / "storage.json").write_text('{"after_queries_bytes":4096}')
            self.assertEqual(
                audit(source, [("postgres", out)], 20)["subjects"]["postgres"][
                    "storage"
                ]["after_queries_bytes"],
                4096,
            )
            (out / "a-after-schema-change-dense-seconds.json").write_text("[]")
            with self.assertRaises(ValueError):
                audit(source, [("postgres", out)], 20)
            for field in ("sequential_p95_ms", "recall_at_k"):
                self.assertEqual(set(subject[field]), {"dense", "lexical", "hybrid"})
                self.assertTrue(all(value >= 0 for value in subject[field].values()))

    def test_parent_rls_and_lexical_query(self):
        import psycopg
        from postgres_partition_serving import TENANTS, MigrationPg

        for partitioned in (True, False):
            name = "migration" + uuid.uuid4().hex[:10]
            engine = MigrationPg(
                os.environ["OFFICEQA_TEST_PARTITION_PG"], name, partitioned=partitioned
            )
            try:
                engine.create(2)
                engine.evolve()
                engine.insert(
                    [
                        dict(
                            id=t,
                            tenant=t,
                            page=t + "#page=1",
                            body="calibration",
                            vec=[1, 0],
                            review_band=1,
                        )
                        for t in TENANTS
                    ]
                )
                engine.finish()
                self.assertEqual(engine.indexed_counts(), {"rows": 3})
                for t in TENANTS:
                    with engine.readers[t].connection() as reader:
                        self.assertEqual(
                            reader.execute(f"SELECT tenant FROM {name}").fetchall(),
                            [(t,)],
                        )
                        if partitioned:
                            with self.assertRaises(
                                psycopg.errors.InsufficientPrivilege
                            ):
                                reader.execute(f"SELECT 1 FROM {name}_archive")
                    q = {
                        "tenant": t,
                        "question": "xenolith calibration",
                        "filter": {"field": "review_band", "equals": 1},
                    }
                    for mode in ("lexical", "dense"):
                        self.assertEqual(
                            engine.search(q, [1, 0], mode, 10), [(t, t + "#page=1")]
                        )
            finally:
                engine.close()

    @unittest.skipUnless(
        os.getenv("OFFICEQA_RESTART_TEST_CONTAINER"),
        "needs an isolated restartable subject",
    )
    def test_pg_restart(self):
        from passage_recovery import restart
        from postgres_partition_serving import MigrationPg

        db = MigrationPg(
            os.environ["OFFICEQA_TEST_PARTITION_PG"],
            "restart" + uuid.uuid4().hex[:10],
            partitioned=True,
        )
        self.addCleanup(db.close)
        db.create(2)
        db.insert(
            [
                dict(
                    id="a",
                    tenant="audit",
                    page="a#page=1",
                    body="hello",
                    vec=[1, 0],
                    review_band=1,
                )
            ]
        )
        db.finish()

        def probe():
            hits = db.search(
                dict(tenant="audit", filter=dict(field="review_band", equals=1)),
                [1, 0],
                "dense",
                10,
            )
            self.assertEqual(hits, [("a", "a#page=1")])
            return [hits]

        result = restart(
            os.environ["OFFICEQA_RESTART_TEST_CONTAINER"], [db], [1], probe
        )
        # Docker can assign a new host port on restart. Subsequent fixtures
        # use libpq's existing password environment and the new port.
        os.environ["OFFICEQA_TEST_PARTITION_PG"] = db.writer.info.dsn
        self.assertEqual(result["ordered_page_matches"], [True])
