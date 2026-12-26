import io
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import idle_after_timing as idle
from matched_passage_vm import candidate_settings


class IdleTests(unittest.TestCase):
    def test_timer_only_after_unmodified_shipping(self):
        args = dict(
            idle_after_timing=True,
            antfly_dense_candidate=True,
            ordinal_timing="shipping",
            candidate_timing=True,
        )
        self.assertEqual(candidate_settings(SimpleNamespace(**args)), {})
        for other in (
            dict(ordinal_study=True),
            dict(ordinal_timing="interleaved"),
            dict(ordinal_timing=None),
            dict(verify_ordinal_control=True),
            dict(base_timing=True),
            dict(phase_scratch=True),
            dict(candidate_timing=False),
        ):
            with self.assertRaises(ValueError):
                candidate_settings(SimpleNamespace(**(args | other)))

    def test_clock_boundaries(self):
        self.assertEqual(idle.bounds(2, 5), (3 * 10**9, 5 * 10**9))
        with self.assertRaises(ValueError):
            idle.bounds(12, 13)

    def test_trace_fields_and_rejections(self):
        good = dict(
            kind="posting_checkpoint",
            start_unix_ns=1,
            end_unix_ns=2,
            thread_read_bytes=4096,
            thread_written_bytes=0,
            major_faults=1,
        )
        lines = ["unrelated", "maintenance_io {truncated"]
        for override in [
            dict(extra="sensitive"),
            dict(kind="invalid"),
            dict(end_unix_ns=0),
            dict(major_faults=True),
            dict(thread_read_bytes="sensitive"),
        ]:
            lines.append("maintenance_io " + json.dumps(good | override))
        target = io.StringIO()
        self.assertEqual(idle.worker_trace(lines, target), dict(recorded=1, rejected=5))
        self.assertEqual(json.loads(target.getvalue()), good)

    def test_separate_reader_same_cohort_and_counters(self):
        opened = []

        @contextmanager
        def reader(source, folder, protocol, settings, queries, readers):
            opened.append(settings)
            yield "cid", None
            opened.append("stopped")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                idle,
                "validate_parent",
                return_value=dict(ordinal_timing="shipping", measurement_settings={}),
            ),
            patch.object(idle, "cohort", return_value=([], {}, {})),
            patch.object(idle, "reader", reader),
            patch.object(idle, "wave", return_value=dict(count=408)) as wave,
            patch.object(idle, "collect", return_value=dict(recorded=3, rejected=0)),
            patch.object(
                idle, "guest_second", side_effect=(2, 5, 6, 306, 307, 317, 318, 326)
            ),
            patch.object(idle, "snapshot", return_value={}),
            patch.object(
                idle,
                "counters",
                side_effect=[dict(read_ops=i, peak_bytes=7) for i in (1, 20)],
            ),
            patch.object(idle.time, "sleep") as pause,
        ):
            path = Path(tmp)
            idle.run("parent", path, path, path)
            pause.assert_called_once_with(300)
            self.assertEqual(opened, [{"ANTFLY_BENCH_MAINTENANCE_IO": 1}, "stopped"])
            self.assertEqual(wave.call_count, 3)
            self.assertIs(
                wave.call_args_list[0].args[-1], wave.call_args_list[-1].args[-1]
            )
            stats = json.loads((path / "idle-after-timing.json").read_text())
            self.assertEqual(stats["quiet"]["io"]["read_ops"], 19)
            self.assertEqual(stats["bounds"]["quiet"], [7 * 10**9, 306 * 10**9])
