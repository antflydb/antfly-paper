import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ordinal_study as study
from first_dense import capture
from matched_passage_vm import candidate_settings
from retained_posting_ab import ordinal_profiles, wave
from serving_memory import boundary


class StudyTests(unittest.TestCase):
    def test_mirrored_study_reuses_rankings_and_revalidates_every_open(self):
        queries = [dict(id=str(i), b=[0], question=str(i % 90)) for i in range(408)]
        expected = {q["id"]: ["doc#page=1"] for q in queries}
        gold = {q["id"]: dict(eligible=["doc"]) for q in queries}
        db = Mock()
        db.search.return_value = [(1, "doc#page=1")]
        db.query.return_value = dict(
            hits=dict(hits=[dict(_id=1, _source=dict(page="doc#page=1"))]),
            profile=dict(
                dense_search=dict(
                    ordinal_lookups=2,
                    ordinal_cache_hits=2,
                    ordinal_range_lookups=0,
                    ordinal_partial_hits=0,
                    ordinal_window_lookups=2,
                    constraint_ordinals_ns=900,
                )
            ),
        )
        opened = []

        @contextmanager
        def reader(source, folder, protocol, settings, qs, readers):
            opened.append(settings)
            yield "container", db

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(study, "cohort", return_value=(queries, expected, gold)),
            patch.object(
                study,
                "validate_parent",
                return_value=dict(ordinal_timing="shipping", measurement_settings={}),
            ) as verify,
            patch.object(study, "reader", reader),
            patch.object(study, "idle", return_value={}),
            patch("retained_posting_ab.snapshot", return_value={}),
            patch("retained_posting_ab.counters", return_value=dict(peak_bytes=4)),
            patch.object(study, "_paired_p95", return_value={}),
        ):
            root = Path(tmp)
            study.run("source", root, root, root)
            out = root / "ordinal-study"
            self.assertEqual(verify.call_count, 4)
            self.assertEqual(db.search.call_count, 408 * 8)
            self.assertEqual(db.query.call_count, 408 * 4)
            fill = study.ordinal_settings("expanded-fill")
            self.assertEqual(opened, [{}, fill, fill, {}])
            self.assertEqual(
                json.loads((out / "phase.json").read_text()),
                dict(arms=4, phase="complete"),
            )
            for f in out.iterdir():
                self.assertNotIn("doc#page=1", f.read_text())

    def test_io_deltas_skip_restart_and_exclude_unknown_fields(self):
        from matched_passage_report import phase_io
        from serving_memory import PHASES

        rows = []
        for i, name in enumerate(PHASES):
            rows.append(
                dict(
                    phase=name,
                    start_ns=i * 10,
                    end_ns=i * 10 + 2,
                    private="never export",
                    RssAnon=2,
                    VmRSS=3,
                    anon=5,
                    file=3,
                    peak_bytes=10,
                    read_ops=i if i < 7 else i - 7,
                    write_ops=i,
                    read_bytes=i,
                    write_bytes=i,
                    pgmajfault=i,
                    workingset_refault_file=i,
                )
            )
        with tempfile.TemporaryDirectory() as path:
            file = Path(path) / "samples"

            def report():
                file.write_text("\n".join(map(json.dumps, rows)))
                return phase_io(file)

            result = report()
            self.assertEqual(result["dense"]["delta"]["read_ops"], 1)
            self.assertNotIn("delta", result["recovered"])
            self.assertNotIn("never export", json.dumps(result))
            rows[4]["read_ops"] = 0
            with self.assertRaisesRegex(ValueError, "reset"):
                report()
            rows.pop()
            with self.assertRaisesRegex(ValueError, "missing"):
                report()

    def test_shipping_and_candidates_are_isolated(self):
        base = dict(candidate_timing=True, antfly_dense_candidate=True)

        def settings(name, **flags):
            return candidate_settings(
                SimpleNamespace(**(base | dict(ordinal_timing=name) | flags))
            )

        self.assertEqual(settings("shipping"), {})
        fill = {"ANTFLY_EXPERIMENT_ORDINAL_" + k: 1 for k in ("EXPAND", "FIRST_FILL")}
        self.assertEqual(settings("expanded-fill", ordinal_study=True), fill)
        self.assertEqual(
            settings("interleaved"), dict(fill, ANTFLY_EXPERIMENT_ORDINAL_INTERLEAVED=1)
        )
        self.assertEqual(
            settings("prefix"), dict(fill, ANTFLY_EXPERIMENT_ORDINAL_WINDOW_PREFIX=1)
        )
        for extra in (
            dict(phase_scratch=True),
            dict(base_timing=True),
            dict(verify_ordinal_control=True),
            dict(candidate_timing=False),
            dict(ordinal_map_mib=32),
            dict(memory_timeline=True),
        ):
            with self.assertRaises(ValueError):
                settings("expanded-fill", **extra)
        with self.assertRaises(ValueError):
            settings("prefix", ordinal_study=True)

    def test_freeze_schedule_and_compare_to_the_correct_control(self):
        profile = dict(
            counter_probes=408,
            detailed_probes=408,
            range_probes=408,
            reported=408,
            ordinal_lookups=100,
            ordinal_p95_ms=24.0,
            ordinal_cache_hits=99,
            window_lookups=100,
        )
        with self.assertRaises(ValueError):
            study.schedule(dict(profile, range_probes=407))
        self.assertEqual(len(study.schedule(profile)), 4)
        self.assertEqual(len(study.schedule(dict(profile, ordinal_cache_hits=96))), 6)
        names = study.schedule(dict(profile, ordinal_p95_ms=25, window_lookups=99))
        self.assertEqual(
            names,
            (
                "shipping",
                "expanded-fill",
                "interleaved",
                "prefix",
                "prefix",
                "interleaved",
                "expanded-fill",
                "shipping",
            ),
        )
        queries = [dict(question=str(i % 90)) for i in range(408)]
        with tempfile.TemporaryDirectory() as path:
            out = Path(path)
            for i, ms in enumerate((8, 4, 2, 1, 1, 2, 4, 8)):
                for phase in study.PASSES:
                    (out / f"{i}-{phase}-ms.json").write_text(json.dumps([ms] * 408))
            with patch.object(
                study,
                "_paired_p95",
                side_effect=lambda rows, enabled, groups: [row[0] for row in rows],
            ):
                results = study.paired(out, queries, names)
                self.assertEqual(results["expanded-fill"]["first"], [8, 4, 4, 8])
                self.assertEqual(results["interleaved"]["repeat"], [4, 2, 2, 4])
                self.assertEqual(results["prefix"]["repeat"], [4, 1, 1, 4])
            (out / "4-first-ms.json").write_text("[]")
            with self.assertRaises(ValueError):
                study.paired(out, queries, names)

    def test_same_pages_are_insufficient_and_invalid_profiles_fail(self):
        q = dict(id="q", b=[1])
        gold = {"q": dict(eligible=["doc"])}
        expected = {"q": ["doc#page=1"]}
        hits = [(i, "doc#page=1") for i in ("a", "b")]
        reference = {"q": hits}
        db = Mock()
        db.search.return_value = hits[::-1]
        with (
            patch("retained_posting_ab.snapshot"),
            patch("retained_posting_ab.counters"),
        ):
            with self.assertRaisesRegex(ValueError, "candidate mismatch"):
                wave(db, "child", [q], gold, expected, reference)
            db.search.return_value = [("a", "foreign#page=1")]
            with self.assertRaisesRegex(ValueError, "ineligible"):
                wave(db, "child", [q], gold, expected, reference)
        profile = dict(ordinal_cache_hits=2, ordinal_lookups=4, ordinal_range_lookups=2)
        response = dict(
            hits=dict(hits=[dict(_id=i, _source=dict(page=p)) for i, p in hits]),
            profile=dict(dense_search=profile),
        )
        db.query.return_value = response
        self.assertEqual(
            ordinal_profiles(db, [q], gold, expected, reference)["range_lookups"], 2
        )
        self.assertEqual(capture(response)["ordinal_range_lookups"], 2)
        profile["ordinal_range_lookups"] += 1
        with self.assertRaises(ValueError):
            ordinal_profiles(db, [q], gold, expected, reference)
        with self.assertRaises(ValueError):
            capture(response)

    def test_phase_boundaries_use_only_allowlisted_residency_and_io(self):
        with (
            tempfile.TemporaryDirectory() as path,
            patch(
                "passage_recovery.docker",
                return_value="RssAnon: 42 kB\nVmRSS: 50 kB\nanon 1\nfile 2\nprivate 42",
            ),
            patch("lifecycle.counters", return_value={"read_ops": 4}),
        ):
            args = SimpleNamespace(out=Path(path), restart_container="trial")
            record = args.out / "phase-io.jsonl"
            boundary(args, "cutover")
            self.assertFalse(record.exists())
            args.phase_io = True
            boundary(args, "cutover")
            values = json.loads(record.read_text())
            self.assertNotIn("private", values)
            self.assertEqual(values["RssAnon"], 42 * 1024)
            self.assertEqual(values["read_ops"], 4)
