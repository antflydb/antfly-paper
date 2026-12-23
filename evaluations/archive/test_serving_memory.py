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
