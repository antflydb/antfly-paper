"""Replay 408 scoped OfficeQA queries before and during paced writes to B."""

import argparse
import hashlib
import json
import math
import os
import resource
import secrets
import subprocess
import time
from array import array
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from itertools import islice
from pathlib import Path

from arrival_schedule import TRAFFIC_PROTOCOL, arrival_window
from compare import observations, wait_for_indexed_rows
from corpus import chunk_rows
from dataset import sha256_file
from engines import Antfly, RequestFailed, call, filters
from evidence import is_pdf_migration
from native_documents import publish
from pdf_archive_campaign import port, stop


def write_batches(corpus):
    batch = []
    for row in chunk_rows(corpus):
        for tenant, fields in dict(row["views"], public={}).items():
            identity = hashlib.sha256((tenant + "\0" + row["id"]).encode()).hexdigest()
            batch.append(
                dict(
                    id=identity,
                    body=row["body"],
                    tenant=tenant,
                    page=row["page"],
                    vec=row["b"],
                    **fields,
                )
            )
            if len(batch) == 128:
                yield batch
                batch = []


def pause_until(target):
    time.sleep(max(0, target - time.monotonic()))


def backfill(engine, batches, start, interval):
    timings = []
    retries = 0
    for i, batch in enumerate(batches):
        pause_until(start + i * interval)
        sent = time.monotonic()
        details = {}
        try:
            engine.insert(batch, timings=details, retry_deadline=start + 420)
        except (RuntimeError, OSError) as exc:
            retries += details.get("write_retries", 0)
            if isinstance(exc, RequestFailed) and exc.batch_retry_ms is not None:
                return timings, retries, "write_backpressure_deadline"
            return timings, retries, type(exc).__name__
        retries += details.get("write_retries", 0)
        timings.append([sent - start, time.monotonic() - start])
    return timings, retries, None


def measure(engine, q, eligible, native, begin, *, pdf_dense=False):
    if native or pdf_dense:
        result = engine.query(q, q["a"], "dense" if pdf_dense else "native_hybrid", 100)
        elapsed = time.monotonic() - begin
        hits = result["hits"]["hits"]
        pages = [h["_source"]["page"] for h in hits]
        if any(page.rsplit("#page=", 1)[0] not in eligible for page in pages):
            raise ValueError("ineligible candidate")

        def digest(values):
            return hashlib.sha256(
                json.dumps(values, separators=(",", ":")).encode()
            ).hexdigest()

        return {
            "http_seconds": elapsed,
            "hits": len(hits),
            "digest": digest(list(dict.fromkeys(pages))[:20]),
            **({"candidate_ids": [h["_id"] for h in hits]} if pdf_dense else {}),
            "ids_digest": digest([h["_id"] for h in hits]),
            "score_digest": digest([h["_score"] for h in hits]),
        }
    stages = {}
    pages = observations(engine, q, "a", "hybrid", 100, 20, eligible, stages)
    return {
        "channels": stages,
        "digest": hashlib.sha256(json.dumps(pages).encode()).hexdigest(),
    }


def traffic(engine, queries, eligible, start, native=False, *, pdf_dense=False):
    def read(q, due):
        begin = time.monotonic()
        row = dict(id=q["id"], scheduled=due - start, dispatch=begin - start)
        try:
            row.update(
                measure(
                    engine, q, eligible[q["id"]], native, begin, pdf_dense=pdf_dense
                )
            )
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            row["error"] = (
                "ineligible"
                if "ineligible candidate" in str(exc)
                else type(exc).__name__
            )
        row["latency"] = time.monotonic() - due
        return row

    rows = []
    with (
        arrival_window() if pdf_dense else nullcontext() as window,
        ThreadPoolExecutor(max_workers=8) as pool,
    ):
        pending = []
        for i, q in enumerate(queries):
            due = start + i / 2
            if window is None:
                pause_until(due)
            else:
                window.wait_for_slot(i, due)
            for job in pending.copy():
                if job.done():
                    rows.append(job.result())
                    pending.remove(job)
            if len(pending) == 8:
                rows.append(
                    dict(id=q["id"], scheduled=due - start, error="concurrency_limit")
                )
                continue
            pending.append(pool.submit(read, q, due))
        rows.extend(job.result() for job in pending)
    return sorted(rows, key=lambda r: r["scheduled"])


def summarize(rows, native=False):
    def percentile(values, quantile=0.95):
        return round(1000 * sorted(values)[math.ceil(quantile * len(values)) - 1], 3)

    good = [r for r in rows if "digest" in r]
    errors = Counter(r["error"] for r in rows if "error" in r)
    stats = {
        "scheduled": len(rows),
        "completed": len(good),
        "missed": errors.get("concurrency_limit", 0),
        "errors": dict(errors),
        "ineligible": errors.get("ineligible", 0),
        "p95_ms": percentile([r["latency"] for r in good]) if good else None,
    }
    if good:
        latencies = [r["latency"] for r in good]
        stats["p99_ms"] = percentile(latencies, 0.99)
        stats["max_ms"] = percentile(latencies, 1)
    if native:
        for name, q in (("p95", 0.95), ("p99", 0.99), ("max", 1)):
            stats[f"http_{name}_ms"] = (
                percentile([r["http_seconds"] for r in good], q) if good else None
            )
            stats[f"dispatch_lag_{name}_ms"] = (
                percentile([r["dispatch"] - r["scheduled"] for r in good], q)
                if good
                else None
            )
    else:
        for channel in ("lexical", "dense"):
            stats[channel + "_p95_ms"] = (
                percentile([r["channels"][channel] for r in good]) if good else None
            )
    return stats


def matching_dense_reads(baseline, loaded):
    # A is immutable; compare all candidates including those elided by page deduplication.
    return len(baseline) == len(loaded) == 408 and all(
        idle.get("hits", 0) > 0
        and idle["hits"] == active.get("hits")
        and idle["id"] == active["id"]
        and idle["digest"] == active["digest"]
        and idle["ids_digest"] == active["ids_digest"]
        and idle["score_digest"] == active["score_digest"]
        for idle, active in zip(baseline, loaded, strict=True)
    )


def check_cosine_order(source_rows, queries, rows, eligible):
    """Check returned candidates against frozen vectors and row metadata after timing."""
    wanted = {key for row in rows for key in row.get("candidate_ids", [])}
    found = {}

    def unit(values):
        norm = math.hypot(*values)
        if not math.isfinite(norm) or not norm:
            raise ValueError("invalid frozen cosine vector")
        return array("d", (value / norm for value in values))

    for source in source_rows:
        vector = None
        for tenant, fields in dict(source["views"], public={}).items():
            key = hashlib.sha256((tenant + "\0" + source["id"]).encode()).hexdigest()
            if key in wanted:
                if vector is None:
                    vector = unit(source["a"])
                found[key] = (
                    vector,
                    dict(fields, tenant=tenant),
                    source["page"].rsplit("#page=", 1)[0],
                )
        if len(found) == len(wanted):
            break
    if wanted != found.keys():
        raise ValueError("unresolved candidate IDs in frozen A")
    comparable = inverted = out_of_scope = duplicates = 0
    for row, query in zip(rows, queries, strict=True):
        if row["id"] != query["id"]:
            raise ValueError("query and candidate receipts disagree")
        keys = row.get("candidate_ids", [])
        duplicates += len(keys) - len(set(keys))
        query_vector = unit(query["a"])
        required = filters(query)
        previous = []
        for key in keys:
            candidate, fields, document = found[key]
            if document not in eligible[query["id"]] or any(
                fields.get(k) != v for k, v in required.items()
            ):
                out_of_scope += 1
            score = math.fsum(
                x * y for x, y in zip(query_vector, candidate, strict=True)
            )
            for earlier in previous:
                if abs(earlier - score) > 1e-6:
                    comparable += 1
                    inverted += earlier < score
            previous.append(score)
    return dict(
        comparable_pairs=comparable,
        inverted_pairs=inverted,
        duplicate_hits=duplicates,
        out_of_scope=out_of_scope,
        tolerance=1e-6,
    )


def run(args):
    queries = [
        q
        for q in json.loads((args.corpus / "queries.json").read_text())
        if q["phase"] == "after-schema-change"
    ]
    judgments = json.loads((args.workload / "judgments.json").read_text())
    if len({q["id"] for q in queries}) != 408 or len(queries) != 408:
        raise ValueError("expected the full evolved workload")
    eligible = {q["id"]: set(judgments[q["id"]]["eligible"]) for q in queries}
    b_root = args.corpus
    expected_a, b_dim = 616832, 384
    if args.pdf_dense:
        manifest = json.loads((args.corpus / "manifest.json").read_text())
        if not is_pdf_migration(manifest):
            raise ValueError("expected a frozen PDF representation migration")
        expected_a = manifest["counts"]["a_rows"]
        b_root = args.corpus / "b"
        b_dim = len(next(chunk_rows(b_root))["b"])
    batches = list(islice(write_batches(b_root), 176))
    if len(batches) != 176:
        raise ValueError("incomplete frozen write workload")
    frozen = hashlib.sha256()
    for batch in batches:
        frozen.update(json.dumps(batch, separators=(",", ":"), sort_keys=True).encode())
    password = secrets.token_hex(24)
    admin = "admin:" + password
    os.environ["ARCHIVE_ANTFLY_AUTH"] = admin
    ep = port()
    url = f"http://127.0.0.1:{ep}"
    binary_sha = sha256_file(args.binary)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
    if soft != resource.RLIM_INFINITY and soft < target:
        resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    fds = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    with (args.out / "server.log").open("w") as log:
        proc = subprocess.Popen(
            [
                args.binary,
                "standalone",
                "--host",
                "127.0.0.1",
                "--port",
                str(ep),
                "--auth",
                "true",
                "--health",
                "false",
                "--data-dir",
                args.database,
            ],
            stdout=log,
            stderr=log,
            env=dict(os.environ, ANTFLY_BOOTSTRAP_ADMIN_PASSWORD=password),
        )
    try:
        for _ in range(120):
            try:
                tables = call(url + "/db/v1/tables", "GET", auth=admin)
                break
            except (OSError, RuntimeError) as exc:
                if proc.poll() is not None:
                    raise RuntimeError("startup failed") from exc
                time.sleep(1)
        else:
            raise TimeoutError("server startup")
        sources = [
            t
            for t in tables
            if t["name"].endswith("a")
            and (args.pdf_dense or t["schema"].get("index_sort"))
        ]
        if len(sources) != 1:
            raise ValueError("expected one source A table")
        a = Antfly(url, sources[0]["name"], access="api_key")
        a.text_index = a.full_text_index(sources[0])
        a.create_readers()
        a.readers = {t: a.api_key(user.split(":")[0]) for t, user in a.readers.items()}

        def warm(q, require_hits=False):
            if args.native_hybrid or args.pdf_dense:
                row = measure(
                    a,
                    q,
                    eligible[q["id"]],
                    args.native_hybrid,
                    time.monotonic(),
                    pdf_dense=args.pdf_dense,
                )
                if require_hits and not row["hits"]:
                    raise ValueError("empty readiness probe")
            else:
                observations(
                    a,
                    q,
                    "a",
                    "hybrid",
                    100,
                    20,
                    eligible[q["id"]],
                    require_hits=require_hits,
                )

        deadline = time.monotonic() + 180
        probe = queries[283]
        while True:
            try:
                warm(probe, require_hits=True)
                break
            except (RuntimeError, ValueError) as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        "restored A did not serve the readiness probe"
                    ) from exc
                time.sleep(1)
        counts = wait_for_indexed_rows(a, expected_a, "restored A")
        for q in queries if args.pdf_dense else queries[:4]:
            warm(q)
        b = Antfly(url, "latencybackfillb", "write", access="api_key")
        b.create(b_dim, evolved=True)
        time.sleep(
            30
        )  # Allow restored shard maintenance to settle before offering traffic.
        print("baseline", flush=True)
        baseline = traffic(
            a,
            queries,
            eligible,
            time.monotonic(),
            args.native_hybrid,
            pdf_dense=args.pdf_dense,
        )
        publish(args.out / "baseline.json", baseline)
        admission = None
        paced = batches
        if args.pdf_dense:
            before = time.monotonic()
            print("waiting for first B acknowledgement", flush=True)
            first, attempts, error = backfill(b, batches[:1], before, 1.2)
            admission = {
                "seconds": time.monotonic() - before,
                "write_retries": attempts,
                "acknowledged_rows": 128 if first else 0,
                "error": error,
            }
            publish(args.out / "writer-admission.json", admission)
            if error:
                publish(
                    args.out / "summary.json",
                    {
                        "binary_sha256": binary_sha,
                        "qualified": False,
                        "writer_admission": admission,
                        "a_counts": counts,
                        "offered_write_batches": len(batches),
                        "baseline": summarize(baseline, native=True),
                        "traffic_protocol": TRAFFIC_PROTOCOL,
                        "nofile_soft": fds,
                    },
                )
                raise RuntimeError(
                    "writer admission failed before the concurrent trial"
                )
            paced = batches[1:]
        print("backfill", flush=True)
        start = time.monotonic() + 0.1
        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(backfill, b, paced, start, 1.2)
            loaded = traffic(
                a,
                queries,
                eligible,
                start,
                args.native_hybrid,
                pdf_dense=args.pdf_dense,
            )
            publish(args.out / "during.json", loaded)
            writes, retries, write_error = writer.result()
        committed_batches = len(writes) + int(admission is not None)
        # A transport failure can leave the last commit outcome unknown. Waiting
        # for an inferred exact count would hide the original failure receipt.
        if write_error is None:
            b_counts = wait_for_indexed_rows(b, committed_batches * 128, "paced B")
        else:
            try:
                b_counts = b.indexed_counts()
            except (RuntimeError, OSError, KeyError):
                b_counts = None
        end_write = writes[-1][1] if writes else 0
        timings = [r["scheduled"] + r.get("latency", 0) for r in loaded]
        overlapped = sum(
            "digest" in r and r["scheduled"] + r["latency"] <= end_write for r in loaded
        )
        publish(args.out / "write-times.json", writes)
        last_read = max(timings)
        acks_by_quarter = [0] * 4
        for _, ack in writes:
            if ack <= last_read:
                acks_by_quarter[min(3, int(4 * ack / last_read))] += 1
        acks_during_reads = sum(acks_by_quarter)
        slow_reads = sum(
            args.max_read_ms is not None
            and row.get("latency", 0) * 1000 > args.max_read_ms
            for row in baseline + loaded
        )
        oracle = (
            check_cosine_order(
                chunk_rows(args.corpus / "a"), queries, baseline, eligible
            )
            if args.pdf_dense
            else None
        )
        stable_candidates = (
            matching_dense_reads(baseline, loaded) if args.pdf_dense else None
        )
        qualified = (
            args.pdf_dense
            and write_error is None
            and committed_batches == len(batches)
            and all(acks_by_quarter)
            and overlapped == len(queries)
            and slow_reads == 0
            and stable_candidates
            and oracle["comparable_pairs"] > 0
            and not any(
                oracle[k] for k in ("inverted_pairs", "duplicate_hits", "out_of_scope")
            )
        )
        publish(
            args.out / "summary.json",
            dict(
                binary_sha256=binary_sha,
                nofile_soft=fds,
                a_counts=counts,
                b_counts=b_counts,
                native_hybrid=args.native_hybrid,
                pdf_dense=args.pdf_dense,
                traffic_protocol=TRAFFIC_PROTOCOL if args.pdf_dense else "sleep",
                qualified=qualified if args.pdf_dense else None,
                cosine_order=oracle,
                all_candidate_ids_and_scores_stable=stable_candidates,
                max_read_budget_ms=args.max_read_ms,
                over_budget=slow_reads if args.max_read_ms is not None else None,
                baseline=summarize(baseline, args.native_hybrid or args.pdf_dense),
                during=summarize(loaded, args.native_hybrid or args.pdf_dense),
                write_batches=committed_batches,
                writer_admission=admission,
                offered_write_batches=len(batches),
                write_retries=retries
                + (admission["write_retries"] if admission else 0),
                write_error=write_error,
                last_write_seconds=end_write,
                last_read_seconds=last_read,
                completed_before_last_write=overlapped,
                write_acks_during_reads=acks_during_reads,
                write_acks_by_read_window_quarter=acks_by_quarter,
                latest_write_dispatch_lag_ms=round(
                    1000
                    * max(
                        (sent - i * 1.2 for i, (sent, _) in enumerate(writes)),
                        default=0,
                    ),
                    3,
                ),
                baseline_during_rank_changes=sum(
                    r["digest"] != s["digest"]
                    for r, s in zip(baseline, loaded, strict=True)
                    if "digest" in r and "digest" in s
                ),
                baseline_during_comparable=sum(
                    "digest" in r and "digest" in s
                    for r, s in zip(baseline, loaded, strict=True)
                ),
                queries_sha256=sha256_file(args.corpus / "queries.json"),
                judgments_sha256=sha256_file(args.workload / "judgments.json"),
                b_ids_sha256=hashlib.sha256(
                    "".join(row["id"] for batch in batches for row in batch).encode()
                ).hexdigest(),
                b_input_sha256=frozen.hexdigest(),
            ),
        )
        if args.pdf_dense and not qualified:
            raise RuntimeError("PDF dense qualification failed; inspect summary.json")
    finally:
        stop(proc)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("corpus", "workload", "database", "binary", "out"):
        p.add_argument("--" + name, type=Path, required=True)
    modes = p.add_mutually_exclusive_group()
    modes.add_argument(
        "--pdf-dense",
        action="store_true",
        help="qualify scoped dense reads on a disposable restored PDF image index during frozen passage writes",
    )
    modes.add_argument(
        "--native-hybrid",
        action="store_true",
        help="issue one native lexical+vector request and record ordered ID, score and page digests",
    )
    p.add_argument(
        "--max-read-ms",
        type=float,
        help="fail PDF dense qualification if any scheduled read exceeds this budget",
    )
    args = p.parse_args()
    if args.max_read_ms is not None and (
        not args.pdf_dense
        or not math.isfinite(args.max_read_ms)
        or args.max_read_ms <= 0
    ):
        p.error("--max-read-ms requires --pdf-dense and a finite positive budget")
    args.out.mkdir(parents=True, exist_ok=False)
    run(args)
