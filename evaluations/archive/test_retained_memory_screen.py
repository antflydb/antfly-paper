import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import matched_passage_vm as vm
import retained_memory_screen as screen
import serving_memory


class ScreeningTests(unittest.TestCase):
    def test_timing_removes_only_the_benchmark_flags(self):
        args = SimpleNamespace(antfly_dense_candidate=True, candidate_timing=True)
        control = vm.candidate_settings(args)
        self.assertEqual(control, screen.screen_arms()[0][1])
        self.assertTrue(control)
        self.assertTrue(all(k.startswith("ANTFLY_EXPERIMENT_") for k in control))
        self.assertLess(len(control), len(vm.dense_candidate_settings()))
        args.ordinal_map_mib = 64
        self.assertEqual(
            vm.candidate_settings(args), dict(control, ANTFLY_DENSE_ORDINAL_MAP_MIB=64)
        )
        for k in (
            "fixed_memory_passes",
            "serving_memory",
            "owner_allocations",
            "memory_timeline",
            "postcutover_effort",
        ):
            with self.assertRaisesRegex(ValueError, "isolated"):
                vm.candidate_settings(SimpleNamespace(**vars(args), **{k: True}))

    def test_export_requires_all_controls_and_verified_measurements(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            arms = screen.screen_arms()
            for i, (name, settings) in enumerate(arms):
                limit = settings.get("ANTFLY_DENSE_ORDINAL_MAP_MIB", 128)
                memory = dict(
                    RssAnon=123,
                    ordinal_forward=0,
                    ordinal_reverse=0,
                    ordinal_limit=limit * 2**20,
                    ordinal_bypasses=10,
                    trim_total=0,
                    private=1234,
                )
                row = dict(arm=i, config=name, settings=settings, memory=memory)
                for phase in ("first", "repeat"):
                    (path / f"{i}-{phase}-ms.json").write_text(
                        json.dumps(list(range(96, 0, -1)))
                    )
                    row[phase] = dict(
                        count=96,
                        p50_ms=48,
                        p95_ms=92,
                        p99_ms=96,
                        io=dict(read_ops=10, read_bytes=20, private=1234),
                    )
                (path / f"{i}.json").write_text(json.dumps(row))
            phase = path / "phase.json"
            phase.write_text(json.dumps(dict(phase="complete", arms=len(arms))))
            rows = screen.summarize_screen(path)
            self.assertEqual(len(rows), len(arms))
            self.assertEqual(rows[0]["first"]["p95_ms"], 92)
            self.assertNotIn("private", json.dumps(rows))
            phase.write_text(json.dumps(dict(phase="repeat", arm=6)))
            with self.assertRaisesRegex(ValueError, "incomplete"):
                screen.summarize_screen(path)
            phase.write_text(json.dumps(dict(phase="complete", arms=len(arms))))
            (path / "1-first-ms.json").write_text(json.dumps([1] * 96))
            with self.assertRaisesRegex(ValueError, "latency"):
                screen.summarize_screen(path)
            (path / "1-first-ms.json").write_text(json.dumps([1] * 95))
            with self.assertRaisesRegex(ValueError, "cohort"):
                screen.summarize_screen(path)
            bad = json.loads((path / "1.json").read_text())
            bad["memory"]["ordinal_limit"] = 0
            (path / "1.json").write_text(json.dumps(bad))
            with self.assertRaisesRegex(ValueError, "budget"):
                screen.summarize_screen(path)

    def test_screen_changes_one_setting(self):
        arms = screen.screen_arms()
        self.assertEqual(arms[0], arms[-1])
        baseline = set(arms[0][1].items())
        for name, settings in arms[1:-1]:
            self.assertEqual(len(baseline ^ set(settings.items())), 1, name)

    @patch("retained_memory_screen.docker")
    def test_only_stopped_owned_volumes_can_be_copied(self, docker):
        cid = "a" * 64
        image = "sha256:" + "b" * 64
        volume = "c" * 64
        info = dict(
            Id=cid,
            Image=image,
            Config={"Labels": {"officeqa.matched": "1"}},
            State=dict(Status="exited", ExitCode=0),
            Mounts=[dict(Name=volume, Type="volume", Destination="/antflydb")],
        )
        docker.side_effect = ["", json.dumps([info]), cid]
        self.assertEqual(screen.source_volume(cid, image), volume)
        for status, other in (("exited", cid + "\\n" + "d" * 64), ("running", cid)):
            info["State"]["Status"] = status
            docker.side_effect = ["", json.dumps([info]), other]
            with self.assertRaisesRegex(ValueError, "sole-owned"):
                screen.source_volume(cid, image)

    @patch("retained_memory_screen.time.sleep")
    @patch("retained_memory_screen.sample")
    def test_read_memory_rejects_wrong_cap_and_instrumentation(self, sample, _sleep):
        point = dict.fromkeys(serving_memory.REQUIRED, 0)
        sample.return_value = point | dict(
            start_ns=1,
            end_ns=2,
            ordinal_forward=0,
            ordinal_reverse=0,
            ordinal_limit=0,
            ordinal_bypasses=1,
            probe_enabled=0,
            private=42,
        )
        flags = {"ANTFLY_DENSE_ORDINAL_MAP_MIB": 0}
        self.assertNotIn("private", screen.read_memory("id", flags))
        for key in ("ordinal_limit", "ordinal_forward", "probe_enabled"):
            sample.return_value[key] = 1
            with self.assertRaises(ValueError):
                screen.read_memory("id", flags)
            sample.return_value[key] = 0

    def test_fixed_io_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixed-memory.jsonl"
            rows = [
                dict(
                    phase=p,
                    queries=408,
                    read_ops=2,
                    read_bytes=12,
                    private="x",
                    latency_ms={"p50": 1, "p95": 2, "p99": 3, "p100": 4, "extra": "x"},
                )
                for p in ("start", "dense-1", "hybrid-1")
            ]
            path.write_text("\n".join(map(json.dumps, rows)))
            summary = serving_memory.fixed_work(path.parent, 1)
            self.assertEqual(summary["dense-1"]["read_bytes"], 12)
            self.assertNotIn('"x"', json.dumps(summary))
            rows[1]["latency_ms"]["p95"] = 12
            path.write_text("\n".join(map(json.dumps, rows)))
            with self.assertRaises(ValueError):
                serving_memory.fixed_work(path.parent, 1)
