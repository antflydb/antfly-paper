"""Measure one versus eight tenant sessions on one disposable RLS image index."""

import argparse
import hashlib
import json
import math
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import islice
from pathlib import Path

from compare import load
from corpus import chunk_rows
from engines import MAX_INFLIGHT_READS, Pg
from native_documents import publish


class WriteBatches:
    def __init__(self):
        self.batches = []

    def insert(self, rows):
        self.batches.append(rows)


def quantiles(values):
    ordered = sorted(values)
    return {
        f"p{p}_ms": round(1000 * ordered[math.ceil(len(ordered) * p / 100) - 1], 3)
        for p in (50, 95, 99)
    }


def run(args):
    queries = [
        q
        for q in json.loads((args.corpus / "queries.json").read_text())
        if q["phase"] == "after-schema-change"
    ]
    if len(queries) != 408:
        raise ValueError("expected 408 evolved queries")
    gold = json.loads((args.workload / "judgments.json").read_text())
    # Keep the paced population representative, and fix the stress arm to one tenant.
    paced = queries[::13]
    burst = [q for q in queries if q["tenant"] == "archive"][:32]
    if len(burst) != 32:
        raise ValueError("need 32 queries for the same-tenant bursts")
    batches = WriteBatches()
    load(
        batches,
        args.corpus / "b",
        "b",
        True,
        live_rows=islice(chunk_rows(args.corpus / "b"), 4096),
        batch_size=64,
    )
    write_batches = batches.batches[:64]
    if len(write_batches) != 64:
        raise ValueError("insufficient frozen B rows")

    prefix = "pool" + secrets.token_hex(4)
    with ExitStack() as resources:
        a = Pg(args.endpoint, prefix + "a")
        resources.callback(a.close)
        a.create(768)
        a.evolve()
        count = load(
            a,
            args.corpus / "a",
            "a",
            True,
            live_rows=islice(chunk_rows(args.corpus / "a"), 8192),
        )
        a.finish()
        if a.indexed_counts()["rows"] != count:
            raise RuntimeError("A coverage mismatch")
        pools = {8: a.readers, 1: {}}
        for tenant, existing in a.readers.items():
            single = Pg.reader_pool(existing.conninfo, 1)
            resources.callback(single.close)
            single.open(wait=True)
            pools[1][tenant] = single

        def read(q):
            stages = {}
            start = time.monotonic()
            hits = a.search(q, q["a"], "dense", 100, timings=stages)
            end = time.monotonic()
            eligible = set(gold[q["id"]]["eligible"])
            if any(page.rsplit("#page=", 1)[0] not in eligible for _, page in hits):
                raise RuntimeError("ineligible result")
            return {
                **stages,
                "elapsed": end - start,
                "done": end,
                "hits": len(hits),
                "digest": hashlib.sha256(json.dumps(hits).encode()).hexdigest(),
            }

        result = {"a_rows": count, "arms": []}
        reference = None
        for arm, size in enumerate((1, 8, 8, 1)):
            a.readers = pools[size]
            b = Pg(args.endpoint, prefix + "b" + str(arm), reader_pool_size=1)
            try:
                b.create(768)
                b.evolve()
                for q in paced + burst:
                    read(q)
                ready = threading.Event()

                def write(b, ready):
                    start = time.monotonic()
                    for i, batch in enumerate(write_batches):
                        time.sleep(max(0, start + i * 0.4 - time.monotonic()))
                        b.insert(batch)
                        ready.set()
                    return time.monotonic()

                with (
                    ThreadPoolExecutor(1) as writer,
                    ThreadPoolExecutor(MAX_INFLIGHT_READS) as readers,
                ):
                    writes = writer.submit(write, b, ready)
                    while not ready.wait(0.1):
                        if writes.done():
                            writes.result()
                            raise RuntimeError("no concurrent writes")
                    start = time.monotonic()
                    pending = []
                    for i, q in enumerate(paced):
                        time.sleep(max(0, start + i * 0.5 - time.monotonic()))
                        pending.append(readers.submit(read, q))
                    paced_rows = [f.result() for f in pending]
                    burst_rows = []
                    for i in range(0, len(burst), 8):
                        wave = [readers.submit(read, q) for q in burst[i : i + 8]]
                        burst_rows.extend(f.result() for f in wave)
                    last_write = writes.result()
                if max(x["done"] for x in paced_rows + burst_rows) >= last_write:
                    raise RuntimeError("write window ended before read workload")
                samples = paced_rows + burst_rows
                ranking = [x["digest"] for x in samples]
                if reference is None:
                    reference = ranking
                if ranking != reference or not any(x["hits"] for x in samples):
                    raise RuntimeError("rankings changed or every query was empty")
                summary = {
                    "sessions_per_tenant": size,
                    "b_rows": b.indexed_counts()["rows"],
                }
                if summary["b_rows"] != sum(map(len, write_batches)):
                    raise RuntimeError("B coverage mismatch")
                for mode, rows in (
                    ("paced", paced_rows),
                    ("same_tenant_bursts", burst_rows),
                ):
                    summary[mode] = {
                        "reads": len(rows),
                        "nonempty": sum(bool(x["hits"]) for x in rows),
                        **{
                            key: quantiles([x[key] for x in rows])
                            for key in (
                                "pool_wait_seconds",
                                "execute_fetch_seconds",
                                "elapsed",
                            )
                        },
                    }
                result["arms"].append(summary)
                print("completed pool arm", arm, size, flush=True)
            finally:
                a.readers = pools[8]
                b.close()
        result["same_ordered_results"] = True
        publish(args.out, result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--endpoint", required=True, help="disposable PostgreSQL database"
    )
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--workload", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    run(parser.parse_args())
