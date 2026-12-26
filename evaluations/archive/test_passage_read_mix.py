import unittest
from pathlib import Path

from passage_read_mix import READ, category, summarize


class TestReads(unittest.TestCase):
    def test_issue(self):
        record = "3.77: block_rq_issue: 253,16 RA 16384 () 126 + 32 [worker]"
        self.assertEqual(READ.search(record).groups(), ("253,16", "126", "32"))
        self.assertIsNone(READ.search(record.replace(" RA ", " W ")))

    def test_extent_boundary(self):
        result = summarize(
            [(99, 1), (100, 8), (102, 8), (108, 4), (109, 2), (120, 4)],
            {(100, 108, "a"), (108, 112, "b")},
        )
        self.assertEqual(
            result["reads"], {"unmapped_or_cross_extent": 3, "a": 1, "b": 2}
        )
        self.assertEqual(result["read_bytes"]["b"], 3072)
        with self.assertRaises(ValueError):
            summarize([], {(0, 4, "a"), (3, 7, "b")})

    def test_file_categories(self):
        self.assertEqual(
            category(Path("table-db/indexes/vec/posting-segments/segment-12.afps")),
            "postings",
        )
        self.assertEqual(
            category(Path("table-db/source-vectors/foo.afvb")), "vector_blocks"
        )
        self.assertEqual(
            category(Path("table-db/indexes/full_text_index_v1/0")), "text"
        )
        self.assertEqual(category(Path("table-db/foo")), "table_other")
