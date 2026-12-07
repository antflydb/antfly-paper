import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor


@unittest.skipUnless(
    os.getenv("OFFICEQA_TEST_PARTITION_PG"), "requires a disposable pgvector database"
)
class PostgresReaderTest(unittest.TestCase):
    def test_roles_sessions_and_search_timing(self):
        from compare import observations
        from engines import Pg

        name = "pooltest" + uuid.uuid4().hex[:8]
        pg = Pg(os.environ["OFFICEQA_TEST_PARTITION_PG"], name, reader_pool_size=2)
        self.addCleanup(pg.close)
        pg.create(2)
        pg.insert(
            [
                {
                    "id": t,
                    "tenant": t,
                    "page": t + "#page=1",
                    "vec": [1, 0],
                    "body": "hello",
                    "review_band": 1,
                }
                for t in ("public", "audit", "archive")
            ]
        )
        barrier = threading.Barrier(2, timeout=5)

        def inspect():
            with pg.readers["audit"].connection() as reader:
                barrier.wait()
                return reader.execute(
                    "SELECT pg_backend_pid(), current_user, current_setting('hnsw.iterative_scan')"
                ).fetchone()

        with ThreadPoolExecutor(2) as workers:
            rows = [f.result() for f in [workers.submit(inspect) for _ in range(2)]]
        self.assertEqual(len({r[0] for r in rows}), 2)
        self.assertTrue(all(r[1:] == (name + "audit", "strict_order") for r in rows))
        q = {
            "id": "q",
            "tenant": "audit",
            "a": [1, 0],
            "question": "hello",
            "filter": {"field": "review_band", "equals": 1},
        }
        stages = {}
        self.assertEqual(
            observations(pg, q, "a", "hybrid", 10, 10, {"audit"}, pg_timings=stages),
            ["audit#page=1"],
        )
        for channel in ("dense", "lexical"):
            self.assertGreaterEqual(stages[channel]["pool_wait_seconds"], 0)
            self.assertGreater(stages[channel]["execute_fetch_seconds"], 0)
