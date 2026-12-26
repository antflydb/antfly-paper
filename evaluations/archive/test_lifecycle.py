import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lifecycle import audit_lifecycle, counters, difference, distribution
from matched_passage_report import summarize_reads


class LifecycleTests(unittest.TestCase):
    def test_counters(self):
        with patch(
            "lifecycle.docker",
            side_effect=[
                "usage_usec 250000\nuser_usec 123",
                "1:1 rbytes=32 wbytes=15 rios=1 wios=2\n1:2 rbytes=8 wbytes=8 rios=1 wios=1",
                "1024",
            ],
        ):
            metrics = counters("container")
        self.assertEqual(
            metrics,
            dict(
                cpu_s=0.25,
                peak_bytes=1024,
                read_bytes=40,
                write_bytes=23,
                read_ops=2,
                write_ops=3,
            ),
        )
        self.assertEqual(difference(metrics, metrics)["lifetime_peak_bytes"], 1024)
        with self.assertRaises(ValueError):
            difference(metrics, dict(metrics, write_bytes=0))

    def test_receipts(self):
        rows = [
            dict(
                slot=0,
                arrival=0,
                completed=0.1,
                ineligible=0,
                hit_count=1,
                cited_page_returned=True,
            ),
            dict(slot=1, arrival=0.5, error="load generator at concurrency limit"),
        ]
        values = dict(
            read_bytes=100, write_bytes=500, lifetime_peak_bytes=1024, cpu_s=0.1
        )
        scope = dict(
            initial_batch_size=128,
            initial_batches=1,
            initial_write_ms=distribution([0.25]),
            initial_resources=values,
            evolution_resources=values,
            query_resources=values,
            initial_logical_bytes=250,
            concurrent=summarize_reads(rows, 2),
        )
        run = dict(
            engine="postgres",
            rows=100,
            lifecycle=scope,
            results={},
            load_seconds=dict(
                initial_create_load_finish=2,
                schema_change_and_population=0.8,
                indexed_count_wait=0.1,
            ),
        )
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root)
            storage = dict(after_restart_bytes=1000)
            (folder / "insert-seconds.json").write_text("[0.25]")
            (folder / "concurrent.json").write_text(json.dumps(rows))
            (folder / "recovery.json").write_text(
                json.dumps(
                    dict(
                        verified_s=0.3,
                        counts=[{"rows": 100}],
                        ordered_page_matches=[True],
                    )
                )
            )
            summary = audit_lifecycle(folder, run, storage)
            self.assertFalse(summary["passed"])
            self.assertEqual(summary["initial_write_amplification"], 2)
            self.assertEqual(summary["after_restart_bytes_per_row"], 10)
            self.assertEqual(summary["initial_rows_per_s"], 50)
            (folder / "concurrent.json").write_text(json.dumps(rows[:1]))
            with self.assertRaises(ValueError):
                audit_lifecycle(folder, run, storage)
