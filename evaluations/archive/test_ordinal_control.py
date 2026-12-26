import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import ordinal_control as control


class OrdinalControlTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_WINDOWS": 1,
            "ANTFLY_EXPERIMENT_OWNER_SLABS": 1,
        }
        self.queries = [
            dict(id=str(i), phase="after-schema-change", b=[1]) for i in range(408)
        ]
        self.gold = {q["id"]: {"eligible": ["doc"]} for q in self.queries}
        self.expected = {q["id"]: ["doc#page=1", "doc#page=2"] for q in self.queries}
        self.stats = dict(ordinal_lookups=3)
        self.hits = [
            dict(_id=str(i), _source={"page": f"doc#page={i}"}) for i in (1, 2)
        ]
        self.db = Mock()
        self.db.query.return_value = {
            "hits": {"hits": self.hits},
            "profile": {"dense_search": self.stats},
        }

    def verify(self):
        return control.verify_pages(self.db, self.queries, self.gold, self.expected)

    def test_same_tree_keeps_non_cache_options_and_counts_all_queries(self):
        receipt = dict(settings=control.uncached(self.settings), **self.verify())
        self.assertEqual(receipt["settings"]["ANTFLY_EXPERIMENT_OWNER_SLABS"], 1)
        self.assertEqual(
            receipt["settings"]["ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_RANGES"], 0
        )
        self.assertEqual(self.db.query.call_count, 408)
        self.assertEqual(
            control.control_receipt(self.settings, receipt),
            dict(ordered_page_matches=408, ordinal_lookups=1224),
        )
        for changed in [
            dict(ordered_page_matches=407),
            dict(settings=self.settings),
            dict(ordinal_lookups=0),
        ]:
            with self.assertRaises(ValueError):
                control.control_receipt(self.settings, receipt | changed)

    def test_rejects_cache_activity_missing_proof_and_ranking_errors(self):
        for field in ("ordinal_cache_hits", "ordinal_window_lookups"):
            self.stats[field] = 1
            with self.assertRaisesRegex(ValueError, "active"):
                self.verify()
            del self.stats[field]
        self.stats.clear()
        with self.assertRaisesRegex(ValueError, "did not exercise"):
            self.verify()
        self.stats["ordinal_lookups"] = 3
        self.expected["407"].reverse()
        with self.assertRaisesRegex(ValueError, "ordered pages"):
            self.verify()
        self.gold["0"]["eligible"] = []
        with self.assertRaisesRegex(ValueError, "ineligible"):
            self.verify()
        self.queries.reverse()
        with self.assertRaisesRegex(ValueError, "cohort"):
            self.verify()

    def test_read_only_validation_of_parent_and_cleanup_on_mismatch(self):
        source = "a" * 64
        image = "sha256:" + "b" * 64
        volume = "c" * 64
        commands = []
        stopped = "running:0"
        owner = source

        def docker(*cmd):
            commands.append(cmd)
            if cmd[0] == "inspect":
                return {
                    "{{.Image}}": image,
                    '{{index .Config.Labels "officeqa.matched"}}': "1",
                    "{{.State.Status}}:{{.State.ExitCode}}": stopped,
                    "{{json .Mounts}}": json.dumps(
                        [dict(Name=volume, Destination="/antflydb", Type="volume")]
                    ),
                    "{{.State.ExitCode}}": "0",
                }[cmd[2]]
            if cmd[0] == "ps":
                return "" if cmd[1] == "-q" else owner
            if cmd[0] == "run":
                self.assertEqual(cmd[cmd.index("--volumes-from") + 1], source)
                return "child"
            if cmd[0] == "exec":
                return "8:0 riops=6000"
            self.assertIn(cmd[0], ["stop", "rm"])
            self.assertEqual(cmd[-1], "child")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(control, "docker", docker),
            patch.object(control, "verify_candidate"),
            patch.object(control, "open_subject", return_value=self.db),
        ):
            root = Path(tmp)
            folder = root / "1-antfly"
            (folder / "rankings").mkdir(parents=True)
            for path, data in [
                (
                    root / "protocol.json",
                    dict(
                        images=dict(antfly=image),
                        verify_ordinal_control=True,
                        candidate_timing=True,
                        device="/dev/vda",
                        read_iops=6000,
                        measurement_settings=self.settings,
                    ),
                ),
                (folder / "applied.json", self.settings),
                (folder / "device.json", dict(capped_device="8:0")),
                (root / "queries.json", self.queries),
                (root / "judgments.json", self.gold),
                (folder / "rankings/b-after-schema-change-dense.json", self.expected),
            ]:
                path.write_text(json.dumps(data))
            with self.assertRaisesRegex(RuntimeError, "stopped"):
                control.run(source, folder, root, root)
            stopped = "exited:0"
            owner = source + "\nsecond"
            with self.assertRaisesRegex(RuntimeError, "sole"):
                control.run(source, folder, root, root)
            self.assertFalse(any(c[0] == "run" for c in commands))
            owner = source
            self.hits.reverse()
            with self.assertRaisesRegex(ValueError, "ordered pages"):
                control.run(source, folder, root, root)
            self.assertEqual(commands[-1], ("rm", "child"))
            receipt = folder / "ordinal-control.json"
            self.assertFalse(receipt.exists())
            self.hits.reverse()
            control.run(source, folder, root, root)
            self.assertNotIn("doc#", receipt.read_text())
            self.assertEqual(
                json.loads(receipt.read_text())["ordered_page_matches"], 408
            )
