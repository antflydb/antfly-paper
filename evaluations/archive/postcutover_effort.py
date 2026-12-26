"""Private, post-recovery dense diagnostics, separate from cutover timings.

Use the same API-key readers, vectors, filters, search depth, projection and
page-level scoring as the paper. Select knobs only on calibration questions.
Keep per-query and ranking files on the benchmark host.
"""

import hashlib
import json
import math
import random
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass

from engines import filters
from evidence import score_pages
from native_documents import publish
from serving_memory import boundary

# The original score uses omitted API effort (currently 0.50).
EFFORTS = (50, 46, 43, 40, 37, 34, 30, 25, 20)
PG_REFERENCE_MS = 795.27


def question_key(q):
    text = " ".join(q["question"].casefold().split())
    if not text:
        raise ValueError("empty question")
    return hashlib.sha256(text.encode()).digest()


def split(queries):
    groups = sorted({question_key(q) for q in queries})
    if len(groups) < 5:
        raise ValueError("too few distinct questions for held-out evaluation")
    calibration = set(groups[: len(groups) // 5])
    return [q for q in queries if question_key(q) in calibration], [
        q for q in queries if question_key(q) not in calibration
    ]


def percentile(times, q):
    return sorted(times)[math.ceil(len(times) * q) - 1]


def aggregate(rows):
    times = [r["ms"] for r in rows]
    return dict(
        count=len(rows),
        recall=statistics.mean(r["recall"] for r in rows),
        p50_ms=percentile(times, 0.50),
        p95_ms=percentile(times, 0.95),
        p99_ms=percentile(times, 0.99),
        max_ms=max(times),
        empty=sum(not r["pages"] for r in rows),
    )


def select(summary):
    # Freeze both finalists before evaluating held-out queries. Report any
    # recall tradeoff, even if no candidate beats the historical reference.
    baseline = summary[50]
    others = [e for e in summary if e != 50]
    quality = [e for e in others if summary[e]["recall"] >= baseline["recall"] - 0.005]
    quick = [e for e in others if summary[e]["p95_ms"] < PG_REFERENCE_MS]
    first = (
        min(quality, key=lambda e: summary[e]["p95_ms"])
        if quality
        else max(others, key=lambda e: summary[e]["recall"])
    )
    second = (
        max(quick, key=lambda e: (summary[e]["recall"], -summary[e]["p95_ms"]))
        if quick
        else min(others, key=lambda e: summary[e]["p95_ms"])
    )
    return list(dict.fromkeys([50, first, second]))


@dataclass
class DenseView:
    engine: object
    percent: int

    def search(self, q, vector, mode, depth):
        if mode != "dense":
            raise ValueError("expected dense-only diagnostic")
        r = self.engine.query(
            q,
            vector,
            mode,
            depth,
            effort=None if self.percent == 50 else self.percent / 100,
        )
        return [(hit["_id"], hit["_source"]["page"]) for hit in r["hits"]["hits"]]


def measure(db, queries, gold, args, observe, efforts, out, phase):
    from lifecycle import counters, difference

    before = counters(args.restart_container)
    by_effort = {e: [] for e in efforts}
    # Balance who goes first on each query. None of these timed requests
    # includes profiling, I/O sampling or ground-truth scoring.
    with (out / (phase + ".jsonl")).open("x") as stream:
        for index, q in enumerate(queries):
            qid = q["id"]
            eligible = set(gold[qid]["eligible"])
            shift = index % len(efforts)
            order = efforts[shift:] + efforts[:shift]
            if index // len(efforts) % 2:
                order = order[::-1]
            for e in order:
                view = DenseView(db, e)
                start = time.monotonic()
                pages = observe(view, q, "b", "dense", args.depth, args.k, eligible)
                elapsed = 1000 * (time.monotonic() - start)
                quality = score_pages({qid: gold[qid]}, {qid: pages}, args.k)
                if quality["ineligible"]:
                    raise ValueError("ineligible page")
                row = dict(
                    index=index,
                    effort=e,
                    ms=elapsed,
                    pages=pages,
                    recall=quality["recall"],
                )
                by_effort[e].append(row)
                stream.write(json.dumps(row) + "\n")
            stream.flush()
            if index % 8 == 0 or index + 1 == len(queries):
                publish(
                    out / "progress.json",
                    dict(phase=phase, finished=index + 1, total=len(queries)),
                )
    publish(
        out / (phase + "-io.json"), difference(before, counters(args.restart_container))
    )
    return by_effort


def paired(queries, control, candidate):
    groups = defaultdict(list)
    for i, q in enumerate(queries):
        groups[question_key(q)].append(i)
    groups = list(groups.values())
    rng = random.Random(591)
    deltas, ratios = [], []
    for _ in range(3000):
        ids = [i for g in rng.choices(groups, k=len(groups)) for i in g]
        deltas.append(
            sum(candidate[i]["recall"] - control[i]["recall"] for i in ids) / len(ids)
        )
        ratios.append(
            percentile([candidate[i]["ms"] for i in ids], 0.95)
            / percentile([control[i]["ms"] for i in ids], 0.95)
            - 1
        )
    return dict(
        recall_delta_ci=[percentile(deltas, p) for p in (0.025, 0.975)],
        p95_change_ci=[percentile(ratios, p) for p in (0.025, 0.975)],
    )


def repeat_default(db, selected, gold, args, observe, out):
    """Three uninterrupted passes after restart, before changing search effort."""
    original = args.out / "b-after-schema-change-dense.json"
    prior = json.loads(original.read_text()) if original.exists() else None
    summary = []
    for number in range(1, 4):
        name = f"repeat-{number}"
        rows = measure(db, selected, gold, args, observe, [50], out, name)[50]
        if prior is None:
            prior = {q["id"]: r["pages"] for q, r in zip(selected, rows, strict=True)}
        groups = defaultdict(list)
        for q, row in zip(selected, rows, strict=True):
            field = next((k for k in filters(q) if k != "tenant"), "tenant")
            groups[field].append(row)
        summary.append(
            dict(
                pass_number=number,
                all_queries=aggregate(rows),
                by_filter={k: aggregate(v) for k, v in groups.items()},
                ordered_page_matches=sum(
                    prior[q["id"]] == r["pages"]
                    for q, r in zip(selected, rows, strict=True)
                ),
                io=json.loads((out / (name + "-io.json")).read_text()),
            )
        )
        publish(out / "repeats.json", summary)
        boundary(args, name)


def projection_control(db, queries, gold, args, indices, out):
    """Alternate the first arm. Measure cgroup deltas outside the scored runs."""
    from lifecycle import counters, difference

    samples = []
    for n, index in enumerate(indices):
        q = queries[index]
        eligible = set(gold[q["id"]]["eligible"])
        ranks = {}
        for ids_only in (bool(n % 2), not bool(n % 2)):
            before = counters(args.restart_container)
            start = time.monotonic()
            response = db.query(
                q, q["b"], "dense", args.depth, profile=True, ids_only=ids_only
            )
            elapsed = 1000 * (time.monotonic() - start)
            resource = difference(before, counters(args.restart_container))
            hits = response["hits"]["hits"]
            if not ids_only and any(
                hit["_source"]["page"].rsplit("#page=", 1)[0] not in eligible
                for hit in hits
            ):
                raise ValueError("ineligible projection candidate")
            ranks[ids_only] = [h["_id"] for h in hits]
            samples.append(
                dict(
                    index=index,
                    ids_only=ids_only,
                    first=ids_only == bool(n % 2),
                    ms=elapsed,
                    io=resource,
                    profile=response.get("profile", {}).get("dense_search", {}),
                )
            )
        if ranks[False] != ranks[True]:
            raise ValueError("projecting page changed ordered result IDs")
    publish(out / "projection.json", samples)


def profile(db, queries, args, gold, observations, finalists, out):
    # Profile a small, fixed sample, including the slow tail of every filter.
    groups = defaultdict(list)
    for i, q in enumerate(queries):
        group = next((k for k in filters(q) if k != "tenant"), "tenant")
        groups[group].append(i)
    samples, indices = [], []
    for group, ids in groups.items():
        ids.sort(key=lambda i: observations[50][i]["ms"])
        for i in dict.fromkeys(
            ids[math.ceil(len(ids) * p) - 1] for p in (0.5, 0.95, 0.99, 1.0)
        ):
            indices.append(i)
            q = queries[i]
            for e in finalists:
                response = db.query(
                    q,
                    q["b"],
                    "dense",
                    args.depth,
                    profile=True,
                    effort=None if e == 50 else e / 100,
                )
                eligible = set(gold[q["id"]]["eligible"])
                if any(
                    h["_source"]["page"].rsplit("#page=", 1)[0] not in eligible
                    for h in response["hits"]["hits"]
                ):
                    raise ValueError("ineligible profile candidate")
                data = response.get("profile", {}).get("dense_search", {})
                samples.append(
                    dict(
                        group=group,
                        effort=e,
                        index=i,
                        eligible_documents=len(eligible),
                        observed_ms=observations[e][i]["ms"],
                        profile=data,
                    )
                )
    publish(out / "profiles.json", samples)
    projection_control(db, queries, gold, args, indices, out)


def run_diagnostic(db, queries, gold, args, observe):
    selected = [q for q in queries if q["phase"] == "after-schema-change"]
    if len({q["id"] for q in selected}) != len(selected):
        raise ValueError("duplicate queries")
    out = args.out / "effort"
    out.mkdir()
    if (
        getattr(args, "serving_memory", False) or getattr(args, "repeat_default", False)
    ) and not args.postcutover_effort:
        publish(
            out / "protocol.json",
            dict(
                efforts=[50],
                k=args.k,
                depth=args.depth,
                all_queries=len(selected),
                repeats_only=True,
            ),
        )
        return repeat_default(db, selected, gold, args, observe, out)
    calibration, heldout = split(selected)
    protocol = dict(
        efforts=EFFORTS,
        k=args.k,
        depth=args.depth,
        all_queries=len(selected),
        calibration_queries=len(calibration),
        heldout_queries=len(heldout),
        pg_reference_ms=PG_REFERENCE_MS,
    )
    publish(out / "protocol.json", protocol)
    repeat_default(db, selected, gold, args, observe, out)
    rows = measure(db, calibration, gold, args, observe, EFFORTS, out, "calibration")
    summary = {e: aggregate(v) for e, v in rows.items()}
    finalists = select(summary)
    publish(out / "selection.json", dict(calibration=summary, finalists=finalists))
    # A fresh pass covers all 408 variants in their original sequence. Only
    # queries excluded from selection contribute to the held-out comparison.
    measured = measure(db, selected, gold, args, observe, finalists, out, "validation")
    withheld = {q["id"] for q in heldout}
    test = {
        e: [row for q, row in zip(selected, v, strict=True) if q["id"] in withheld]
        for e, v in measured.items()
    }
    result = {
        e: dict(
            all_queries=aggregate(measured[e]),
            heldout=aggregate(test[e]),
            paired=paired(heldout, test[50], test[e]) if e != 50 else {},
        )
        for e in finalists
    }
    publish(out / "result.json", result)
    # Repeated queries on adjacent settings may share cached data. Confirm
    # each fixed setting separately over the original schedule before profiling.
    serial = {}
    for effort in reversed(finalists):
        block = measure(
            db, selected, gold, args, observe, [effort], out, f"serial-{effort}"
        )[effort]
        test_block = [
            row for q, row in zip(selected, block, strict=True) if q["id"] in withheld
        ]
        serial[effort] = dict(
            all_queries=aggregate(block),
            heldout=aggregate(test_block),
            ordered_page_matches=sum(
                a["pages"] == b["pages"]
                for a, b in zip(measured[effort], block, strict=True)
            ),
        )
        publish(out / "serial.json", serial)
    profile(db, selected, args, gold, measured, finalists, out)
    publish(out / "progress.json", {"phase": "complete"})
