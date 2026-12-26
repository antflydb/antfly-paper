import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path

from compare import load
from matched_passage_vm import check_cap


class ProtocolTests(unittest.TestCase):
    def test_paired_dense_uses_same_queries_and_signed_units(self):
        import hashlib

        from matched_passage_report import FINGERPRINT, paired_dense

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queries = root / "queries.json"
            qs = [
                dict(question=str(i % 90), id=str(i), phase="after-schema-change")
                for i in range(408)
            ]
            queries.write_text(json.dumps(qs))
            for name, score, seconds in (("control", 0.25, 2), ("run", 0.5, 1)):
                folder = root / name / "1-antfly" / "rankings"
                folder.mkdir(parents=True)
                protocol = dict(
                    order=["antfly"],
                    prepared_sha256=FINGERPRINT,
                    pilot=False,
                    read_iops=6000,
                    queries_sha256=hashlib.sha256(queries.read_bytes()).hexdigest(),
                )
                (root / name / "protocol.json").write_text(json.dumps(protocol))
                label = "b-after-schema-change-dense"
                pages = {q["id"]: ["private"] for q in qs}
                (folder / f"{label}.json").write_text(json.dumps(pages))
                (folder / f"{label}-seconds.json").write_text(
                    json.dumps([seconds] * len(qs))
                )
                quality = dict(
                    k=20, recall=score, per_query={k: dict(recall=score) for k in pages}
                )
                results = {label: dict(p95_seconds=seconds, quality=quality)}
                (folder / "result.json").write_text(json.dumps(dict(results=results)))
            actual = paired_dense(root / "control", root / "run", queries)
            self.assertEqual(actual["ordered_page_matches"], 408)
            self.assertEqual(actual["p95_change_pct_ci"], [-50, -50])
            self.assertEqual(actual["recall_change_pp_ci"], [25, 25])
            self.assertNotIn("private", json.dumps(actual))
            p = root / "run" / "protocol.json"
            p.write_text(json.dumps(dict(protocol, read_iops=300)))
            with self.assertRaisesRegex(ValueError, "mismatched input"):
                paired_dense(root / "control", root / "run", queries)
            p.write_text(json.dumps(protocol))
            (folder / f"{label}.json").write_text(json.dumps(pages, sort_keys=True))
            with self.assertRaises(ValueError):
                paired_dense(root / "control", root / "run", queries)

    def test_memory_timing_checks_first_pass_and_both_ingestion_intervals(self):
        from matched_passage_report import memory_outcome

        control = dict(
            ready_s=100,
            last_write_s=95,
            b_rows=3901463,
            serving_and_restart_passed=True,
        )
        dense = dict(p95_ms=794.99, recall_at_20=0.26)
        candidate = dict(control, first_replacement_pass={"dense": dense})
        pair = {"ordered_page_matches": 408}
        first = memory_outcome(control, candidate, pair)
        self.assertTrue(all(first["checks"].values()))
        candidate.update(last_write_s=100, serving_and_restart_passed=False)
        dense.update(p95_ms=795, recall_at_20=0.25999)
        pair["ordered_page_matches"] -= 1
        checks = memory_outcome(control, candidate, pair)["checks"]
        self.assertTrue(checks.pop("control_correct"))
        self.assertFalse(any(checks.values()))
        candidate.update(last_write_s=95, ready_s=106)
        self.assertFalse(
            memory_outcome(control, candidate, pair)["checks"][
                "ingestion_within_budget"
            ]
        )
        candidate.update(last_write_s=107)
        with self.assertRaisesRegex(ValueError, "convergence"):
            memory_outcome(control, candidate, pair)

    def test_memory_timing_rejects_mixed_treatment(self):
        from unittest.mock import patch

        from matched_passage_report import matched_memory_timing
        from matched_passage_vm import dense_candidate_settings

        opts = {
            k: v
            for k, v in dense_candidate_settings().items()
            if not k.startswith("ANTFLY_BENCH_")
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old, new = root / "old", root / "new"
            old.mkdir()
            new.mkdir()
            policy = "ANTFLY_EXPERIMENT_PHASE_SCRATCH"
            cfg = dict(
                candidate_timing=True,
                order=["antfly"],
                pilot=False,
                antfly_b_layout="shared",
                read_iops=6000,
                device="test",
                prepared_sha256="p",
                guest_cpus=4,
                guest_memory_bytes=8 * 2**30,
                guest_kernel="test",
                corpus_manifest_sha256="c",
                queries_sha256="q",
                probe=284,
                qps=2,
                max_inflight=8,
                measurement_settings=opts,
            )
            (old / "protocol.json").write_text(json.dumps(cfg))

            def compare(**changes):
                (new / "protocol.json").write_text(json.dumps(dict(cfg, **changes)))
                return matched_memory_timing(old, new, root / "queries")

            with self.assertRaisesRegex(ValueError, "treatment"):
                compare(measurement_settings=opts | {policy: 1, "OTHER": 1})
            with self.assertRaisesRegex(ValueError, "workloads"):
                compare(read_iops=300)
            with self.assertRaisesRegex(ValueError, "uninstrumented"):
                compare(candidate_timing=False)
            row = dict(
                ready_s=100,
                last_write_s=95,
                b_rows=3901463,
                serving_and_restart_passed=True,
                first_replacement_pass={"dense": dict(p95_ms=750, recall_at_20=0.262)},
            )
            with (
                patch(
                    "matched_passage_report.summarize", return_value=dict(trials=[row])
                ),
                patch(
                    "matched_passage_report.paired_dense",
                    return_value={"ordered_page_matches": 408},
                ),
            ):
                self.assertTrue(
                    all(
                        compare(measurement_settings=opts | {policy: 1})[
                            "checks"
                        ].values()
                    )
                )

                (old / "protocol.json").write_text(
                    json.dumps(dict(cfg, base_timing=True, measurement_settings={}))
                )
                receipt = compare(measurement_settings=opts | {policy: 1})
                self.assertTrue(receipt["base_timing"])
                self.assertEqual(receipt["controls"], sorted([*opts, policy]))
                with self.assertRaisesRegex(ValueError, "treatment"):
                    compare(measurement_settings={policy: 1})
                with self.assertRaisesRegex(ValueError, "treatment"):
                    compare(base_timing=True)

    def test_base_timing_disallows_every_candidate_setting(self):
        from types import SimpleNamespace

        from matched_passage_vm import candidate_settings

        args = dict(
            candidate_timing=True, antfly_dense_candidate=True, base_timing=True
        )
        self.assertEqual(candidate_settings(SimpleNamespace(**args)), {})
        for delta in (
            dict(candidate_timing=False),
            dict(phase_scratch=True),
            dict(verify_ordinal_control=True),
            dict(first_dense_profile=True),
            dict(ordinal_map_mib=0),
        ):
            with self.assertRaises(ValueError):
                candidate_settings(SimpleNamespace(**(args | delta)))

    def test_dense_repeats_recheck_order_and_never_export_pages(self):
        from matched_passage_report import dense_repeats

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            effort = root / "effort"
            effort.mkdir()
            self.assertIsNone(dense_repeats(root))
            pages = {str(i): [f"private{i}", "second"] for i in range(408)}
            (root / "b-after-schema-change-dense.json").write_text(json.dumps(pages))
            series = [
                dict(index=i, effort=50, ms=100, pages=v)
                for i, v in enumerate(pages.values())
            ]
            summaries = []
            for n in (1, 2, 3):
                if n == 3:
                    series[0]["pages"].reverse()
                (effort / f"repeat-{n}.jsonl").write_text(
                    "\n".join(map(json.dumps, series))
                )
                summaries.append(
                    dict(
                        pass_number=n,
                        ordered_page_matches=408,
                        all_queries={"p95_ms": 100},
                    )
                )
            summary = effort / "repeats.json"
            summary.write_text(json.dumps(summaries))
            with self.assertRaises(ValueError):
                dense_repeats(root)
            summaries[2]["ordered_page_matches"] = 407
            summary.write_text(json.dumps(summaries))
            report = dense_repeats(root)
            self.assertEqual(
                [r["ordered_page_matches"] for r in report], [408, 408, 407]
            )
            self.assertNotIn("private", json.dumps(report))
            summary.write_text(json.dumps(summaries[:2]))
            with self.assertRaises(ValueError):
                dense_repeats(root)

    def test_dense_candidate_matches_retained_treatment(self):
        from matched_passage_vm import dense_candidate_settings

        settings = dense_candidate_settings()
        self.assertEqual(
            settings,
            {
                "ANTFLY_EXPERIMENT_HOT_POSTING_MIB": 320,
                "ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_WINDOWS": 1,
                "ANTFLY_EXPERIMENT_ORDINAL_EXPAND": 1,
                "ANTFLY_EXPERIMENT_ORDINAL_MIB": 64,
                "ANTFLY_EXPERIMENT_LSM_RELEASE_MIB": 128,
                "ANTFLY_EXPERIMENT_DENSE_REPLAY_SUBTREES": 1,
                "ANTFLY_BENCH_HBC_WRITE_PROFILE": 1,
                "ANTFLY_BENCH_MEMORY_ATTRIBUTION": 1,
                "ANTFLY_BENCH_MEMORY_ATTRIBUTION_EVERY": 128,
            },
        )

    def test_dense_candidate_requires_exact_image_and_running_settings(self):
        from unittest.mock import patch

        from matched_passage_vm import candidate_image, verify_candidate

        image = "sha256:" + "1" * 64
        setting = {"ANTFLY_EXPERIMENT_HOT_POSTING_MIB": 320}
        with patch("matched_passage_vm.docker", return_value=image) as docker:
            for invalid in ("latest", image[:-1], None):
                with self.assertRaises(ValueError):
                    candidate_image(invalid)
            docker.assert_not_called()
            self.assertEqual(candidate_image(image), image)
            docker.side_effect = [image, "320"]
            verify_candidate("cid", image, setting)
            docker.side_effect = [image, "256"]
            with self.assertRaises(RuntimeError):
                verify_candidate("cid", image, setting)
            docker.side_effect = ["other"]
            with self.assertRaises(RuntimeError):
                verify_candidate("cid", image, setting)

    def test_no_candidate_with_a_different_layout_or_incomplete_corpus(self):
        from types import SimpleNamespace

        from matched_passage_vm import run

        values = dict(
            antfly_dense_candidate=True,
            engine="antfly",
            pilot=False,
            antfly_tenant_tables=False,
        )
        for change in (
            dict(pilot=True),
            dict(engine="postgres"),
            dict(antfly_tenant_tables=True),
        ):
            with self.assertRaises(ValueError):
                run(SimpleNamespace(**dict(values, **change)))

    def test_replacement_summary_separates_repeats_and_private_records(self):
        from matched_passage_report import scored_replacement

        scores = {
            "b-after-schema-change-" + mode: dict(
                queries=408,
                p95_seconds=0.8,
                quality=dict(
                    queries=408,
                    k=20,
                    recall=0.26,
                    ineligible=0,
                    per_query={"private": {}},
                ),
            )
            for mode in ("lexical", "dense", "hybrid")
        }
        scores["b-original-dense"] = {"p95_seconds": 99}
        dense = scores["b-after-schema-change-dense"]["quality"]
        dense["ineligible"] = 2
        result = scored_replacement(scores)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "b-after-schema-change-dense-seconds.json"
            path.write_text(json.dumps([0.1] * 350 + [0.8] * 57 + [2.0]))
            first = scored_replacement(scores, Path(tmp))["dense"]
            self.assertEqual(first["p50_ms"], 100)
            self.assertEqual(first["p100_ms"], 2000)
            path.write_text(json.dumps([0.2] * 408))
            with self.assertRaises(ValueError):
                scored_replacement(scores, Path(tmp))
        self.assertNotIn("private", str(result))
        self.assertEqual(
            result["dense"],
            dict(queries=408, p95_ms=800, recall_at_20=0.26, ineligible=2),
        )
        dense["queries"] = 90
        with self.assertRaises(ValueError):
            scored_replacement(scores)

    def test_dense_memory_only_uses_complete_samples_inside_one_pass(self):
        from matched_passage_report import dense_residency

        samples = [
            dict(
                t=i * 20,
                anon=100 - i,
                file=100 + i,
                pgmajfault=i * 3,
                workingset_refault_file=i * 5,
            )
            for i in range(7)
        ]
        result = dense_residency(samples, 20.3, 100.5)
        self.assertEqual(result["samples"], 3)
        self.assertEqual(result["anon_bytes"], dict(first=98, last=96, peak=98))
        self.assertEqual(result["file_bytes"]["last"], 104)
        self.assertEqual(result["pgmajfault"], 6)
        self.assertEqual(result["workingset_refault_file"], 10)
        for bad in ([], samples[:2] + samples[4:], samples[::-1]):
            with self.assertRaises(ValueError):
                dense_residency(bad, 1, 121)
        samples[3]["pgmajfault"] = 0
        with self.assertRaises(ValueError):
            dense_residency(samples, 1, 121)

    def test_memory_monitor_limits_output_and_resumes_after_restart(self):
        import json
        import subprocess
        import tempfile
        from pathlib import Path
        from unittest.mock import Mock, patch

        from matched_passage_vm import monitor_residency

        stop = Mock()
        stop.wait.side_effect = [False, False, True]
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("matched_passage_vm.subprocess.check_output") as read,
        ):
            out = Path(tmp) / "memory.jsonl"
            read.side_effect = [
                subprocess.TimeoutExpired("docker", 8),
                "anon 30\nfile 40\npgmajfault 50\nworkingset_refault_file 60\nunrelated 5\n",
            ]
            monitor_residency("subject", stop, out)
            row = json.loads(out.read_text())
            self.assertIsInstance(row.pop("t"), int)
            self.assertEqual(
                row, dict(anon=30, file=40, pgmajfault=50, workingset_refault_file=60)
            )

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
