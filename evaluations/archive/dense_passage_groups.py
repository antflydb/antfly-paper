"""Summarize complete dense passes by eligible passage count on the private host."""

import argparse
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path

from postcutover_effort import percentile


def read(path):
    return json.loads(path.read_text())


def eligible_counts(queries, gold, shards):
    # Each source passage occurs once inside a particular tenant's view.
    # b_rows also counts copies in the other views and would overstate eligibility.
    def count(name):
        key = hashlib.sha256(name.encode()).hexdigest()
        return shards[key]["chunks"]

    return [
        sum(count(name) for name in set(gold[q["id"]]["eligible"])) for q in queries
    ]


def group_latency(counts, times, total):
    groups = defaultdict(list)
    for count, ms in zip(counts, times, strict=True):
        if not 0 < count <= total or not math.isfinite(ms) or ms < 0:
            raise ValueError("invalid selectivity or duration")
        groups[count].append(ms)
    slow = percentile(times, 0.95)
    return {
        n: dict(
            fraction_of_all_rows=n / total,
            queries=len(v),
            p50_ms=percentile(v, 0.50),
            p95_ms=percentile(v, 0.95),
            p99_ms=percentile(v, 0.99),
            tail_count=sum(t >= slow for t in v),
        )
        for n, v in sorted(groups.items())
    }


def report(corpus, workload, rankings):
    queries = [
        q for q in read(corpus / "queries.json") if q["phase"] == "after-schema-change"
    ]
    gold = read(workload / "judgments.json")
    shards = {p.stem: read(p)["counts"] for p in (corpus / "receipts").glob("*.json")}
    total = read(corpus / "manifest.json")["counts"]["b_rows"]
    if sum(t["b_rows"] for t in shards.values()) != total:
        raise ValueError("coverage mismatch")
    counts = eligible_counts(queries, gold, shards)
    label = "b-after-schema-change-dense"
    first = read(rankings / (label + ".json"))
    if list(first) != [q["id"] for q in queries]:
        raise ValueError("query order mismatch")
    times = [float(t) * 1000 for t in read(rankings / (label + "-seconds.json"))]
    result = {"cutover": group_latency(counts, times, total)}
    folder = rankings / "effort"
    for phase in ("repeat-1", "repeat-2", "repeat-3"):
        if not (folder / (phase + "-io.json")).is_file():
            break
        with (folder / (phase + ".jsonl")).open() as stream:
            rows = [json.loads(line) for line in stream]
        if any(r["index"] != i or r["effort"] != 50 for i, r in enumerate(rows)):
            raise ValueError("unexpected repeat order or effort")
        result[phase] = group_latency(counts, [r["ms"] for r in rows], total)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("corpus", "workload", "rankings"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(report(args.corpus, args.workload, args.rankings), indent=2))
