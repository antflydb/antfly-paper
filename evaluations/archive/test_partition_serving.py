import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace


@unittest.skipUnless(
    os.getenv("OFFICEQA_TEST_PARTITION_PG"), "requires a disposable pgvector database"
)
class ServingTest(unittest.TestCase):
    def test_all_modes_roles_and_resume(self):
        from dataset import sha256_file
        from native_documents import publish
        from postgres_partition_serving import run

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "inputs"
            work = root / "work"
            out = root / "out"
            shard = corpus / "b/documents/fixture.jsonl"
            for path in (shard.parent, corpus / "receipts", work, out):
                path.mkdir(parents=True)
            vec = [1.0] + [0.0] * 767
            rows = [
                {
                    "page": f"{t}.pdf#page=1",
                    "id": f"{t}-chunk",
                    "views": {t: {"review_band": "open"}},
                    "b": vec,
                    "body": "calibration",
                }
                for t in ("archive", "audit")
            ]
            shard.write_text("".join(json.dumps(r) + "\n" for r in rows))
            publish(
                corpus / "receipts/fixture.json", {"sha256": {"b": sha256_file(shard)}}
            )
            queries = [
                {
                    "id": t,
                    "phase": "after-schema-change",
                    "question": "calibration",
                    "tenant": t,
                    "filter": {"field": "review_band", "equals": "open"},
                    "b": vec,
                }
                for t in ("archive", "audit")
            ]
            queries.append(
                {
                    "id": "public",
                    "phase": "original",
                    "tenant": "public",
                    "filter": {},
                    "question": "calibration",
                    "b": vec,
                }
            )
            gold = {
                t: {"eligible": [t + ".pdf"], "pages": [t + ".pdf#page=1"]}
                for t in ("archive", "audit")
            }
            publish(work / "judgments.json", gold)
            publish(corpus / "queries.json", queries)
            publish(work / "provenance.json", {"acquisition_sha256": "fixture"})
            publish(
                corpus / "manifest.json",
                {
                    "dimensions": 768,
                    "counts": {"documents": 1, "b_rows": 4},
                    "acquisition_sha256": "fixture",
                    "workload_sha256": {
                        "judgments.json": sha256_file(work / "judgments.json")
                    },
                },
            )
            args = SimpleNamespace(
                corpus=corpus,
                workload=work,
                out=out,
                endpoint=os.environ["OFFICEQA_TEST_PARTITION_PG"],
            )
            run(args)
            for mode in ("lexical", "dense", "hybrid"):
                ranks = json.loads(
                    (out / f"b-after-schema-change-{mode}.json").read_text()
                )
                self.assertEqual(ranks, {t: [t + ".pdf#page=1"] for t in gold})
                self.assertEqual(
                    set(
                        json.loads((out / f"b-original-{mode}.json").read_text())[
                            "public"
                        ]
                    ),
                    {v["pages"][0] for v in gold.values()},
                )
            saved = (out / "queries/b-after-schema-change-hybrid/0.json").read_bytes()
            run(args)
            self.assertEqual(
                (out / "queries/b-after-schema-change-hybrid/0.json").read_bytes(),
                saved,
            )
