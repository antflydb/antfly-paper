import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import matched_passage_vm
import postcutover_effort
import serving_memory as memory

WAL = dict(chunks=1, nodes=2, pool=16, pooled_nodes=12, replay=4, retained=23)


def metrics(**updates):
    return "".join(
        f"antfly_dense_serving_wal_{k}_bytes {v}\n" for k, v in (WAL | updates).items()
    )


def point(n):
    return dict(
        start_ns=n * 2,
        end_ns=n * 2 + 1,
        RssAnon=n,
        VmRSS=20,
        anon=99,
        file=20,
        charged=99 - n,
        private="discard",
        **WAL,
    )


class ServingMemoryTests(unittest.TestCase):
    def test_policy_report_distinguishes_missing_and_idle_from_exercised(self):
        points = {
            "cutover": {"charged": 11, "activity": {"scratch_checkpoint_admitted": 0}},
            "dense": {"activity": {"scratch_query_admitted": 3}},
        }
        serving = {"serving_memory_bytes": points}
        memory.separate_activity(serving, {"ANTFLY_EXPERIMENT_PHASE_SCRATCH": 1})
        self.assertEqual(points["cutover"], {"charged": 11})
        self.assertEqual(
            serving["serving_memory_activity"]["dense"]["scratch_query_admitted"], 3
        )
        self.assertEqual(
            serving["scratch_evidence"],
            {
                "construction": "unmeasured",
                "checkpoint": "unexercised",
                "query": "admitted",
            },
        )

    def test_ordinal_scope_first_fill_and_owner_slabs_are_independent(self):
        args = SimpleNamespace(antfly_dense_candidate=True, candidate_timing=True)
        original = matched_passage_vm.candidate_settings(args)
        for flag in ("owner_slabs", "ordinal_first_fill", "ordinal_scope"):
            key = "ANTFLY_EXPERIMENT_" + flag.upper()
            self.assertNotIn(key, original)
            setattr(args, flag, True)
            candidate = matched_passage_vm.candidate_settings(args)
            self.assertEqual(candidate, original | {key: 1})
            self.assertFalse(any(k.startswith("ANTFLY_BENCH_") for k in candidate))
            setattr(args, flag, False)
        with self.assertRaisesRegex(ValueError, "retained"):
            matched_passage_vm.memory_settings(
                SimpleNamespace(retained_memory_screen=True, owner_slabs=True)
            )

    def test_adaptive_memory_policies_and_aggregate_scope_labels(self):
        args = SimpleNamespace(
            serving_memory=True,
            antfly_dense_candidate=True,
            flex_replay=True,
            transient_admission=True,
            io_pressure=True,
        )
        with self.assertRaisesRegex(ValueError, "construction"):
            matched_passage_vm.memory_settings(args)
        args.construction_scratch = True
        settings = matched_passage_vm.memory_settings(args)
        gauges = memory.parse_gauges(
            metrics()
            + """antfly_probe_medium_lsm_read_bytes 65536
antfly_probe_large_checkpoint_bytes 2097152
antfly_probe_unclassified_bytes 98304
antfly_probe_medium_unrecognized_bytes 22
antfly_memory_transient_first_total 102
antfly_memory_trim_budget_total 38
antfly_memory_smaller_window_total 0
antfly_cache_admission_level 2
"""
        )
        with self.assertRaisesRegex(ValueError, "pressure"):
            memory.checked_point(point(1) | dict(admission_level=5), 0)
        sample = memory.checked_point(point(1) | gauges, 0)
        self.assertEqual(65536, sample["probe_medium.lsm_read"])
        self.assertEqual(2097152, sample["probe_large.checkpoint"])
        self.assertEqual(98304, sample["probe_unclassified"])
        self.assertNotIn("probe_medium.unrecognized", sample)
        serving = {"serving_memory_bytes": {"cutover": sample}}
        memory.separate_activity(serving, settings)
        self.assertEqual(
            38, serving["serving_memory_activity"]["cutover"]["trim_budget"]
        )
        self.assertEqual(
            serving["policy_evidence"],
            dict(
                transient_admission="observed",
                io_pressure="unmeasured",
                flex_replay="unexercised",
            ),
        )

    def test_requested_changes_preserve_skew_and_do_not_cross_restart(self):
        def point(n):
            return {
                **{
                    f"probe_{size}.{origin}": 0
                    for origin in memory.ORIGINS
                    for size in ("medium", "large")
                },
                "probe_medium.query": n,
                "probe_large.query": 10,
                "probe_medium": n + 2,
                "probe_large": 12,
                "probe_unclassified": 4,
                "probe_live": 16 + n,
                "probe_small": 2,
                "RssAnon": 9000,
                "charged": 2000,
            }

        points = {name: point(n) for n, name in enumerate(memory.PHASES)}
        points["cutover"]["probe_medium.query"] += 5
        points["cutover"]["probe_live"] -= 3
        fixed = {"fixed-1": point(9)}
        changes = memory.allocation_changes(
            {"serving_memory_bytes": points, "fixed_memory_bytes": fixed}
        )
        self.assertNotIn("recovered", changes)
        self.assertEqual("recovered", changes["repeat-1"]["since"])
        self.assertEqual("hybrid", changes["fixed-1"]["since"])
        self.assertEqual("fixed-1", changes["before_restart"]["since"])
        self.assertEqual(-2, changes["cutover"]["live_bytes"])
        self.assertEqual(6, changes["cutover"]["medium_and_large_bytes"]["query"])
        self.assertEqual(-5, changes["cutover"]["scope_sampling_gap_bytes"])
        self.assertEqual(-3, changes["cutover"]["size_sampling_gap_bytes"])
        del points["dense"]["probe_large.query"]
        old = memory.allocation_changes({"serving_memory_bytes": points})
        self.assertNotIn("dense", old)
        self.assertNotIn("hybrid", old)

    def test_coverage_counts_only_named_scopes_and_preserves_inconsistency(self):
        row = {
            f"probe_{size}.{origin}": 0
            for size in ("medium", "large")
            for origin in memory.ORIGINS
        }
        row.update(probe_medium=200, probe_large=100, probe_unclassified=20)
        row["probe_medium.other"] = 180
        row["probe_large.other"] = 100
        self.assertEqual(0, memory.allocation_coverage(row)["named_fraction"])
        row["probe_large.other"] = 10
        self.assertIsNone(memory.allocation_coverage(row)["named_fraction"])
        row["probe_large.dense_replay"] = 90
        serving = {"serving_memory_bytes": {"cutover": row}}
        memory.separate_activity(serving, {})
        result = serving["allocation_coverage"]["cutover"]
        self.assertEqual(0.3, result["named_fraction"])
        self.assertEqual(20, result["unclassified_bytes"])
        self.assertEqual(190, result["other_scope_bytes"])
        del row["probe_medium.source"]
        self.assertIsNone(memory.allocation_coverage(row))

    def test_scratch_settings(self):
        args = SimpleNamespace(
            serving_memory=True,
            antfly_dense_candidate=True,
            phase_scratch=True,
            file_pressure=True,
        )
        self.assertEqual(
            matched_passage_vm.memory_settings(args),
            dict(ANTFLY_EXPERIMENT_PHASE_SCRATCH=1, ANTFLY_EXPERIMENT_FILE_PRESSURE=1),
        )
        args.query_scratch = True
        with self.assertRaisesRegex(ValueError, "individual"):
            matched_passage_vm.memory_settings(args)
        args.phase_scratch = args.serving_memory = False
        args.candidate_timing = True
        self.assertEqual(
            matched_passage_vm.candidate_settings(args)[
                "ANTFLY_EXPERIMENT_QUERY_SCRATCH"
            ],
            1,
        )
        args.retained_memory_screen = True
        with self.assertRaisesRegex(ValueError, "control"):
            matched_passage_vm.memory_settings(args)

    def test_scratch_activity_is_separate_from_bytes(self):
        body = (
            metrics()
            + """antfly_dense_probe_small_bytes 17
antfly_posting_live_blob_bytes 199
antfly_posting_superseded_generations 6
antfly_resource_budgeted_live_bytes{slice="dense.apply_working_set"} 840
antfly_scratch_construction_peak_bytes 8192
antfly_scratch_query_overflow_total 7
antfly_file_cache_pressured 1
antfly_file_cache_refaults_per_second 1024
antfly_file_cache_major_faults_per_second 103
unknown 17
"""
        )
        sample = point(1) | memory.parse_gauges(body)
        result = memory.checked_point(sample, 0)
        self.assertEqual(result["requested.dense.apply_working_set"], 840)
        self.assertEqual(result["scratch_construction_peak"], 8192)
        self.assertEqual(result["probe_small"], 17)
        self.assertEqual(result["activity"]["scratch_query_overflow"], 7)
        self.assertEqual(result["activity"]["file_cache_refaults_per_second"], 1024)
        self.assertEqual(result["activity"]["posting_superseded_generations"], 6)
        self.assertNotIn("unknown", result)
        self.assertNotIn("activity", memory.checked_point(point(1), 0))
        with self.assertRaisesRegex(ValueError, "pressure"):
            memory.checked_point(sample | dict(file_cache_pressured=2), 0)

    def test_memory_switches_are_independent_and_off_by_default(self):
        flags = SimpleNamespace()
        self.assertEqual(matched_passage_vm.memory_settings(flags), {})
        flags.ordinal_map_mib = 0
        with self.assertRaisesRegex(ValueError, "require serving"):
            matched_passage_vm.memory_settings(flags)
        flags.serving_memory = True
        self.assertEqual(
            matched_passage_vm.memory_settings(flags),
            {"ANTFLY_DENSE_ORDINAL_MAP_MIB": 0},
        )
        flags.owner_allocations = flags.rss_trim = True
        self.assertEqual(len(matched_passage_vm.memory_settings(flags)), 3)
        flags.ordinal_map_mib = -1
        with self.assertRaisesRegex(ValueError, "out of range"):
            matched_passage_vm.memory_settings(flags)

    @patch(
        "lifecycle.counters",
        return_value={"read_ops": 2, "read_bytes": 12, "peak_bytes": 32},
    )
    @patch("serving_memory.sample")
    def test_fixed_passes_reuse_tenant_constraints_and_check_both_orders(
        self, sample, io
    ):
        args = SimpleNamespace(
            out=self.root,
            fixed_memory_passes=2,
            depth=100,
            k=20,
            restart_container="subject",
        )
        queries = [{"id": "private", "phase": "after-schema-change"}]
        gold = {"private": {"eligible": ["eligible"]}}
        for mode in ("dense", "hybrid"):
            (self.root / f"b-after-schema-change-{mode}.json").write_text(
                json.dumps({"private": [mode]})
            )
        sample.side_effect = [point(i) for i in range(1, 6)]
        observe = Mock(side_effect=lambda db, q, gen, mode, depth, k, eligible: [mode])
        memory.repeat_fixed(args, queries, gold, None, observe)
        self.assertEqual(observe.call_count, 4)
        self.assertEqual(io.call_count, 8)
        with self.assertRaisesRegex(ValueError, "incomplete fixed query"):
            memory.fixed_work(self.root, 2)
        for call in observe.call_args_list:
            self.assertEqual(call.args[-1], {"eligible"})
        report = memory.fixed_report(self.root, 2)
        self.assertEqual(report["hybrid-2"]["RssAnon"], 5)
        self.assertNotIn("private", json.dumps(report))
        with self.assertRaisesRegex(ValueError, "missing live linked"):
            memory.fixed_report(self.root, 2, probe=True)
        with self.assertRaises(ValueError):
            memory.fixed_report(self.root, 3)
        (self.root / "fixed-memory.jsonl").unlink()
        sample.side_effect = [point(1), point(2)]
        with self.assertRaisesRegex(ValueError, "changed ordered"):
            memory.repeat_fixed(args, queries, gold, None, Mock(return_value=["dense"]))

    def test_new_kernel_is_optional_and_units_remain_separate(self):
        body = metrics() + (
            "antfly_dense_ordinal_forward_bytes 128\n"
            "antfly_dense_ordinal_reverse_bytes 64\n"
            "antfly_dense_ordinal_bypasses_total 21\n"
            "antfly_dense_probe_enabled 1\n"
            "antfly_dense_probe_sampled_bytes 8192\n"
            "antfly_dense_probe_idle_resident_bytes 4096\n"
            "antfly_dense_probe_private_bytes 100\n"
        )
        gauges = memory.parse_gauges(body)
        self.assertEqual(gauges["ordinal_bypasses"], 21)
        self.assertNotIn("private", json.dumps(gauges))
        sample = memory.checked_point(point(1) | gauges, 0)
        self.assertNotIn("probe_enabled", sample)
        self.assertNotIn("ordinal_bypasses", sample)
        self.assertEqual(sample["probe_idle_resident"], 4096)
        self.assertEqual(sample["ordinal_reverse"], 64)
        with self.assertRaisesRegex(ValueError, "inconsistent allocation"):
            memory.parse_gauges(body.replace("8192", "1"))
        self.assertEqual(memory.parse_gauges(metrics()), WAL)

    def test_structured_batch_log_only_reads_numeric_message(self):
        msg = "antfly_bench_posting_memory roots=1 overlays=0 value_blob_bytes=1 hot_leaf_bytes=9"
        series = memory.batch_counters(
            [json.dumps({"msg": msg, "extra": "private"}).encode(), b"{antfly_bench_"]
        )
        self.assertEqual(series["posting"]["last"]["hot_leaf_bytes"], 9)
        self.assertNotIn("private", json.dumps(series))

    def test_batch_log_only_reports_fixed_numeric_fields(self):
        rows = memory.batch_counters(
            [
                b"private antfly_bench_posting_memory roots=2 overlays=4 value_blob_bytes=24 hot_leaf_bytes=2\n",
                b"antfly_bench_posting_memory roots=1 overlays=5 value_blob_bytes=12 hot_leaf_bytes=7\n",
                b"antfly_bench_hbc_memory nodes=1 quantized=2 vectors=3 metadata=4 pinned=5 accounted=6\n",
                b"antfly_bench_hbc_memory nodes=0 private=39\n",
            ]
        )
        self.assertEqual(rows["posting"]["maxima"]["value_blob_bytes"], 24)
        self.assertEqual(rows["posting"]["last"]["value_blob_bytes"], 12)
        self.assertEqual(rows["hbc"]["samples"], 1)
        self.assertNotIn("private", json.dumps(rows))
        self.assertEqual(memory.batch_counters([]), {})

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_only_fixed_aggregate_counters(self):
        body = metrics() + (
            'antfly_resource_used_bytes{slice="dense.source_payload_state"} 34\n'
            'antfly_resource_used_bytes{slice="private"} 10\n'
            'antfly_lsm_cache_used_bytes{tenant="private"} 44\n'
            "antfly_lsm_cache_used_bytes 42\n"
        )
        self.assertEqual(
            memory.parse_gauges(body),
            WAL | {"dense.source_payload_state": 34, "lsm_cache": 42},
        )
        for bad in (
            "",
            metrics() * 2,
            metrics(pool=-1),
            metrics(pooled_nodes=17),
            metrics(retained=35),
        ):
            with self.assertRaises(ValueError):
                memory.parse_gauges(bad)

    @patch("serving_memory.http.client.HTTPConnection")
    @patch("serving_memory.subprocess.check_output")
    def test_process_vs_cgroup_and_fresh_binding(self, docker, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = metrics().encode()
        raw = "Name:\tprivate\nVmRSS:\t21 kB\nRssAnon: 7 kB\nanon 8000\nfile 9500\n"
        docker.side_effect = [
            "127.0.0.1:123",
            raw,
            "127.0.0.1:456",
            raw,
            "0.0.0.0:4200",
        ]
        for port in (123, 456):
            p = memory.sample("subject")
            connection.assert_called_with(f"127.0.0.1:{port}", timeout=5)
            self.assertEqual((p["RssAnon"], p["anon"]), (7168, 8000))
            self.assertNotIn("private", json.dumps(p))
        with self.assertRaises(ValueError):
            memory.sample("subject")
        self.assertEqual(connection.call_count, 2)

    @patch("serving_memory.sample")
    def test_boundary_order_and_totals(self, sample):
        args = SimpleNamespace(out=self.root, restart_container="test")
        memory.boundary(args, "dense")
        sample.assert_not_called()
        args.serving_memory = True
        for n, phase in enumerate(memory.PHASES, 1):
            sample.return_value = point(n)
            memory.boundary(args, phase)
        self.assertNotIn("private", json.dumps(memory.report(self.root)))
        path = self.root / "serving-memory.jsonl"
        rows = path.read_text().splitlines()
        for bad in [
            rows[1:],
            rows[::-1],
            [*rows, rows[0]],
            [
                json.dumps(dict(point(1), phase=memory.PHASES[0], retained=24)),
                *rows[1:],
            ],
        ]:
            path.write_text("\n".join(bad))
            with self.assertRaises(ValueError):
                memory.report(self.root)

    def test_peak_rss_reports_contemporaneous_gauges(self):
        path = self.root / "samples"
        rows = [
            dict(point(1), rows=90),
            dict(unavailable=True),
            dict(point(2), rows=100),
        ]
        path.write_text("\n".join(map(json.dumps, rows)))
        s = memory.ingest_report(path, 100)
        self.assertEqual((s["samples"], s["unavailable"]), (2, 1))
        self.assertEqual(s["peak_anonymous"]["bytes"]["charged"], 97)
        self.assertNotIn("private", json.dumps(s))
        with self.assertRaises(ValueError):
            memory.ingest_report(path, 99)

    def test_diagnostic_requires_candidate_and_timeline(self):
        for candidate in (True, False):
            with self.assertRaisesRegex(ValueError, "requires the dense candidate"):
                matched_passage_vm.run(
                    SimpleNamespace(
                        antfly_dense_candidate=candidate,
                        serving_memory=True,
                        memory_timeline=not candidate,
                    )
                )

    @patch("serving_memory.sample")
    @patch("matched_passage_vm.subprocess.check_output")
    def test_no_poll_after_cutover(self, docker, sample):
        ranks = self.root / "rankings"
        ranks.mkdir()
        (ranks / "b-write-progress.json").write_text('{"acknowledged_rows":42}')
        docker.return_value = (
            "anon 1\nfile 2\npgmajfault 3\nworkingset_refault_file 4\n"
        )
        sample.return_value = point(1)
        for i in (1, 2):
            stop = Mock()
            stop.wait.side_effect = [False, True]
            matched_passage_vm.monitor_residency(
                "subject", stop, self.root / str(i), True
            )
            (ranks / "cutover-measurements.json").touch()
        sample.assert_called_once_with("subject")
        self.assertEqual(
            json.loads((self.root / "ingest-memory.jsonl").read_text())["rows"], 42
        )

    @patch("postcutover_effort.repeat_default")
    @patch("postcutover_effort.measure")
    def test_repeat_without_sweep(self, measure, repeat):
        args = SimpleNamespace(
            out=self.root,
            serving_memory=True,
            postcutover_effort=False,
            k=20,
            depth=100,
        )
        postcutover_effort.run_diagnostic(None, [], None, args, None)
        repeat.assert_called_once()
        measure.assert_not_called()
