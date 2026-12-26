"""Replay one engine in an isolated deployment using identical page chunks and embeddings."""

import argparse
import hashlib
import json
import math
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from pathlib import Path

from arrival_schedule import TRAFFIC_PROTOCOL, arrival_window
from corpus import MIGRATION_EMBEDDER, archive_embed, chunk_rows
from engines import (
    MAX_INFLIGHT_READS,
    Antfly,
    Lance,
    OpenSearch,
    Pg,
    TenantTables,
    Vespa,
)
from evidence import fuse, is_pdf_migration, score_pages
from native_documents import publish
from serving_memory import boundary


def observations(
    engine,
    query,
    gen,
    mode,
    depth,
    limit,
    eligible=None,
    channel_times=None,
    require_hits=False,
    pg_timings=None,
    dense_samples=None,
):
    channels = ("lexical", "dense") if mode == "hybrid" else (mode,)
    pages, ranks = {}, []
    for channel in channels:
        started = time.monotonic()
        if dense_samples is not None:
            from first_dense import capture

            if mode != "dense" or gen != "b" or pg_timings is not None:
                raise ValueError("profile requires the replacement dense pass")
            response = engine.query(query, query[gen], channel, depth, profile=True)
            hits = [(h["_id"], h["_source"]["page"]) for h in response["hits"]["hits"]]
            dense_samples.append(capture(response))
        elif pg_timings is None:
            hits = engine.search(query, query[gen], channel, depth)
        else:
            pg_timings[channel] = {}
            hits = engine.search(
                query, query[gen], channel, depth, timings=pg_timings[channel]
            )
        if channel_times is not None:
            channel_times[channel] = time.monotonic() - started
        if require_hits and not hits:
            raise ValueError(f"empty {channel} readiness probe")
        if eligible is not None and any(
            page.rsplit("#page=", 1)[0] not in eligible for _, page in hits
        ):
            raise ValueError(
                f"{channel} returned an ineligible candidate for {query['id']}"
            )
        pages.update(hits)
        ranks.append([key for key, _ in hits])
    chunks = fuse(ranks, depth * len(channels))
    return list(dict.fromkeys(pages[k] for k in chunks))[:limit]


def scheduled_reads(
    engine,
    probes,
    gold,
    args,
    mode,
    start,
    window,
    limit=None,
    *,
    compact=False,
    journal=None,
):
    """Eight in-flight slots; each arrival is timed from its scheduled instant."""
    eligible = {q["id"]: set(gold[q["id"]]["eligible"]) for q in probes}

    def serve(i):
        q = probes[i % len(probes)]
        dispatched = time.monotonic() - start
        stages = {}
        row = dict(
            slot=i,
            arrival=i / args.qps,
            dispatched=dispatched,
            id=q["id"],
            channel_seconds=stages,
        )
        try:
            pg_timings = None
            if isinstance(engine, Pg):
                pg_timings = row["postgres_seconds"] = {}
            row["hits"] = observations(
                engine,
                q,
                "a",
                mode,
                args.depth,
                args.k,
                eligible[q["id"]],
                stages,
                pg_timings=pg_timings,
            )
            row["cited_page_returned"] = bool(
                set(row["hits"]).intersection(gold[q["id"]]["pages"])
            )
            row["ineligible"] = score_pages(
                {q["id"]: gold[q["id"]]}, {q["id"]: row["hits"]}, args.k
            )["ineligible"]
            if compact:
                row["hit_count"] = len(row.pop("hits"))
        except Exception as exc:
            row["error"] = str(exc)
        row["completed"] = time.monotonic() - start
        row["latency"] = row["completed"] - row["arrival"]
        return row

    observed, pending = [], []

    def record(row):
        observed.append(row)
        if journal is not None:
            journal.write(json.dumps(row) + "\n")

    with ThreadPoolExecutor(max_workers=MAX_INFLIGHT_READS) as workers:
        i = 0
        while limit is None or i < limit:
            if not window.wait_for_slot(i, start + i / args.qps):
                break
            for job in pending.copy():
                if job.done():
                    record(job.result())
                    pending.remove(job)
            if len(pending) < MAX_INFLIGHT_READS:
                pending.append(workers.submit(serve, i))
            else:
                record(
                    {
                        "slot": i,
                        "arrival": i / args.qps,
                        "id": probes[i % len(probes)]["id"],
                        "error": "load generator at concurrency limit",
                    }
                )
            i += 1
        for job in pending:
            record(job.result())
    return sorted(observed, key=lambda row: row["arrival"])


def migration_rows(path, models, metrics, replacement):
    import itertools

    rows = iter(chunk_rows(path))
    while batch := list(itertools.islice(rows, 32)):
        if models:
            started = time.monotonic()
            vectors = archive_embed([r["body"] for r in batch], models, replacement)
            metrics["model_seconds"] += time.monotonic() - started
            metrics["model_batches"] += 1
            if len(vectors) != len(batch):
                raise ValueError("migration embedder dropped input")
            for row, v in zip(batch, vectors, strict=True):
                expected = row["b"]
                if len(v) != len(expected) or not all(math.isfinite(x) for x in v):
                    raise ValueError("invalid B vector")
                # Independent preparation supplies the expected direction for the same source.
                dot = sum(x * y for x, y in zip(v, expected, strict=True))
                norm = math.sqrt(sum(x * x for x in v) * sum(y * y for y in expected))
                if not norm or dot / norm < 0.999:
                    raise ValueError("migration model disagrees with frozen B vector")
                row["b"] = v
            metrics["embedded_chunks"] += len(batch)
        yield from batch


def load(
    engine,
    path,
    generation,
    evolved,
    *,
    models=None,
    metrics=None,
    progress=None,
    replacement=MIGRATION_EMBEDDER,
    live_rows=None,
    batch_size=None,
    batch_log=None,
    row_limit=None,
    write_samples=None,
):
    partitioned = isinstance(engine, TenantTables)
    if partitioned and row_limit is not None:
        raise ValueError("tenant layout requires the complete workload")
    batches = {}
    count = 0
    batch_size = batch_size or (2048 if isinstance(engine, Lance) else 128)

    def write_batch(rows):
        start = time.monotonic()
        if batch_log is not None or (
            metrics is not None and isinstance(engine, Antfly)
        ):
            timings = {"rows": len(rows), "first_row": count}
            engine.insert(rows, timings=timings)
            if metrics is not None and isinstance(engine, Antfly):
                for key in ("write_retries", "retry_sleep_seconds"):
                    metrics[key] = metrics.get(key, 0) + timings.get(key, 0)
        else:
            engine.insert(rows)
        elapsed = time.monotonic() - start
        if write_samples is not None:
            write_samples.append(elapsed)
        if batch_log is not None:
            timings["write_call_seconds"] = elapsed
            batch_log.write(json.dumps(timings) + "\n")
        if metrics is not None:
            metrics["write_call_seconds"] += elapsed
            metrics["write_batches"] += 1

    for chunk in (
        live_rows
        if live_rows is not None
        else migration_rows(path, models, metrics, replacement)
    ):
        for tenant, meta in {**chunk["views"], "public": {}}.items():
            key = tenant if partitioned else None
            batch = batches.setdefault(key, [])
            identity = hashlib.sha256(
                (tenant + "\0" + chunk["id"]).encode()
            ).hexdigest()
            batch.append(
                dict(
                    id=identity,
                    page=chunk["page"],
                    tenant=tenant,
                    body=chunk["body"],
                    vec=chunk[generation],
                    **{
                        k: v
                        for k, v in meta.items()
                        if evolved or k != "retention_years"
                    },
                )
            )
            if len(batch) == batch_size or count + len(batch) == row_limit:
                write_batch(batch)
                count += len(batch)
                if progress:
                    progress(count)
                if count == row_limit:
                    return count
                batches[key] = []
    for batch in batches.values():
        if batch:
            write_batch(batch)
            count += len(batch)
            if progress:
                progress(count)
    return count


def wait_for_indexed_rows(engine, expected, generation):
    deadline = time.monotonic() + 900
    while True:
        counts = engine.indexed_counts()
        if counts and all(n == expected for n in counts.values()):
            return counts
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"{generation} coverage expected {expected}, observed {counts}"
            )
        time.sleep(1)


def replay(
    engine,
    gen,
    queries,
    args,
    phase,
    gold,
    *,
    modes=("lexical", "dense", "hybrid"),
    suffix="",
):
    selected = [q for q in queries if q["phase"] == phase]
    if not selected:
        raise ValueError(f"no {phase} queries")
    by_mode = {}
    for mode in modes:
        rankings, times = {}, []
        dense_samples = (
            []
            if (
                getattr(args, "first_dense_profile", False)
                and mode == "dense"
                and gen == "b"
                and phase == "after-schema-change"
                and not suffix
            )
            else None
        )
        for q in selected:
            start = time.monotonic()
            rankings[q["id"]] = observations(
                engine,
                q,
                gen,
                mode,
                args.depth,
                args.k,
                set(gold[q["id"]]["eligible"]) if phase != "original" else None,
                dense_samples=dense_samples,
            )
            times.append(time.monotonic() - start)
        if dense_samples is not None:
            publish(args.out / "first-dense-profile.json", dense_samples)
        label = f"{gen}-{phase}-{mode}{suffix}"
        if getattr(args, "retrieval_only", False) or (
            (
                getattr(args, "postcutover_effort", False)
                or getattr(args, "serving_memory", False)
                or getattr(args, "repeat_default", False)
            )
            and gen == "b"
            and phase == "after-schema-change"
        ):
            publish(args.out / (label + "-seconds.json"), times)
        (args.out / (label + ".json")).write_text(json.dumps(rankings))
        if gen == "b" and phase == "after-schema-change":
            boundary(args, mode)
        by_mode[label] = {
            "queries": len(times),
            "p95_seconds": sorted(times)[math.ceil(0.95 * len(times)) - 1],
        }
        if getattr(args, "profile_latency", False) and phase == "after-schema-change":
            ordered = sorted(
                zip(times, selected, strict=True), key=lambda item: item[0]
            )
            samples = []
            for pct in (50, 95, 99):
                seconds, query = ordered[math.ceil(pct * len(times) / 100) - 1]
                samples.append(
                    {"percentile": pct, "seconds": seconds, "id": query["id"]}
                )
            by_mode[label]["profile_probes"] = samples
        if phase != "original":
            by_mode[label]["quality"] = score_pages(
                {q["id"]: gold[q["id"]] for q in selected}, rankings, args.k
            )
    return by_mode


def profile_latency_probes(out, results, queries, engines, depth):
    """Profile the same scoped queries after the measured workload has finished."""
    by_id = {q["id"]: q for q in queries}
    with (out / "latency-profiles.jsonl").open("x") as stream:
        for label, cell in results.items():
            for sample in cell.get("profile_probes", []):
                gen, _, mode = label.partition("-after-schema-change-")
                query = by_id[sample["id"]]
                channels = ("lexical", "dense") if mode == "hybrid" else (mode,)
                for channel in channels:
                    for profiled in (False, True, True, False):
                        row = dict(
                            sample, cell=label, channel=channel, profiled=profiled
                        )
                        try:
                            start = time.monotonic()
                            response = engines[gen].query(
                                query, query[gen], channel, depth, profile=profiled
                            )
                            row["repeat_seconds"] = time.monotonic() - start
                            row["hits"] = len(response["hits"]["hits"])
                            if profiled:
                                row["profile"] = response["profile"]
                        except Exception as exc:
                            row["error"] = type(exc).__name__
                        stream.write(json.dumps(row) + "\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "engine", choices=("antfly", "postgres", "opensearch", "vespa", "lance")
    )
    p.add_argument(
        "--endpoint",
        required=True,
        help="fresh isolated deployment URL, PostgreSQL DSN or Lance directory",
    )
    for key in ("corpus", "workload", "out"):
        p.add_argument("--" + key, type=Path, required=True)
    p.add_argument("--qps", type=float, default=2)
    p.add_argument("--k", type=int, default=20)
    p.add_argument("--depth", type=int, default=100)
    p.add_argument(
        "--migration-models",
        help="rerun B through the pinned model endpoint during the timed build",
    )
    p.add_argument(
        "--original-only",
        action="store_true",
        help="build A and retrieve original-question pages for reader scoring",
    )
    p.add_argument(
        "--readiness-probe-ordinal",
        type=int,
        default=1,
        help="one-based evolved workload query, held fixed across a cohort",
    )
    p.add_argument(
        "--access",
        choices=("default", "api_key", "application", "dls"),
        default="default",
    )
    p.add_argument(
        "--postgres-lexical-control",
        action="store_true",
        help="replay A with disjunctive English lexemes after timing",
    )
    p.add_argument("--b-batch-size", type=int, choices=(128, 512, 2048))
    p.add_argument("--pg-layout", choices=("shared", "partitioned"))
    p.add_argument("--antfly-tenant-tables", action="store_true")
    p.add_argument("--pg-any-lexeme", action="store_true")
    p.add_argument("--passage-pilot", action="store_true")
    p.add_argument(
        "--retrieval-only",
        action="store_true",
        help="score evolved publisher-text A without timing a migration",
    )
    p.add_argument(
        "--restart-container", help="ID of a disposable matched Docker subject"
    )
    p.add_argument("--lifecycle", action="store_true")
    p.add_argument("--lifecycle-container")
    p.add_argument("--profile-latency", action="store_true")
    p.add_argument(
        "--first-dense-profile",
        action="store_true",
        help="Profile the scored first dense pass in a memory diagnostic only",
    )
    p.add_argument("--serving-memory", action="store_true")
    p.add_argument("--repeat-default", action="store_true")
    p.add_argument("--phase-io", action="store_true")
    p.add_argument("--fixed-memory-passes", type=int, choices=range(1, 5), default=0)
    p.add_argument(
        "--postcutover-effort",
        action="store_true",
        help="After recovery, measure dense effort on frozen passage queries separately",
    )
    p.add_argument("--application-reader")
    p.add_argument("--pdf-models")
    p.add_argument("--pdf-refs", type=Path)
    p.add_argument("--replay-catalog", type=Path)
    args = p.parse_args()
    if args.first_dense_profile and not args.serving_memory:
        p.error("first-pass profiles require serving memory diagnostics")
    if args.fixed_memory_passes and not args.serving_memory:
        p.error("fixed passes require serving memory")
    if args.lifecycle and (
        not args.retrieval_only
        or args.qps != 2
        or bool(args.lifecycle_container) != (args.engine != "lance")
    ):
        p.error(
            "lifecycle requires retrieval-only at 2 qps and a disposable server ID except for Lance"
        )
    if args.profile_latency and (args.engine != "antfly" or args.original_only):
        p.error("latency profiles require an Antfly migration")
    if args.phase_io and not args.repeat_default:
        p.error("phase I/O requires matched default repeats")
    if (
        args.postcutover_effort
        or args.antfly_tenant_tables
        or args.serving_memory
        or args.repeat_default
    ) and (
        args.engine != "antfly"
        or not args.restart_container
        or args.passage_pilot
        or args.access != "api_key"
        or args.retrieval_only
        or args.original_only
    ):
        p.error("diagnostics require a full matched Antfly API-key migration")
    if args.b_batch_size and (
        args.engine not in ("antfly", "lance")
        or args.pdf_models
        or args.migration_models
        or args.original_only
    ):
        p.error("batch sweep requires a frozen-vector Antfly or LanceDB build")
    if args.postgres_lexical_control and (
        args.engine != "postgres" or args.original_only
    ):
        p.error("lexical control requires a full PostgreSQL trial")
    supported = {"antfly": {"api_key", "application"}, "opensearch": {"dls"}}
    if args.access != "default" and args.access not in supported.get(
        args.engine, set()
    ):
        p.error("access mode is incompatible with the selected engine")
    if not 0 < args.k <= args.depth or not math.isfinite(args.qps) or args.qps <= 0:
        p.error("require positive qps and 0 < k <= depth")
    with ExitStack() as resources:
        return run(args, resources, p)


def run(args, resources, parser):
    manifest = json.loads((args.corpus / "manifest.json").read_text())
    if "acquisition_sha256" in manifest:
        provenance = json.loads((args.workload / "provenance.json").read_text())
        if provenance["acquisition_sha256"] != manifest["acquisition_sha256"]:
            raise ValueError("workload acquisition differs from corpus")
    queries = json.loads((args.corpus / "queries.json").read_text())
    gold = json.loads((args.workload / "judgments.json").read_text())
    query_ids = [q["id"] for q in queries]
    if len(query_ids) != len(set(query_ids)) or gold.keys() != {
        q["id"] for q in queries if q["phase"] != "original"
    }:
        raise ValueError("corpus queries and workload judgments disagree")
    args.out.mkdir(parents=True, exist_ok=False)
    pdf_migration = is_pdf_migration(manifest)
    tenant_tables = getattr(args, "antfly_tenant_tables", False)
    if tenant_tables and (not pdf_migration or args.pdf_models):
        parser.error("tenant tables require frozen PDF inputs")
    if pdf_migration and (
        args.migration_models
        or args.original_only
        or args.postgres_lexical_control
        or args.b_batch_size
    ):
        parser.error(
            "the representation comparison uses two frozen inputs and a dense-only A"
        )
    if args.retrieval_only and (
        pdf_migration
        or args.original_only
        or args.migration_models
        or args.pdf_models
        or args.postgres_lexical_control
        or args.b_batch_size
    ):
        parser.error(
            "retrieval refresh requires frozen publisher text and no migration"
        )
    if args.restart_container and (
        not pdf_migration or args.engine not in ("postgres", "antfly")
    ):
        parser.error("restart requires a matched passage subject")
    if (args.pg_layout or args.pg_any_lexeme) and args.engine != "postgres":
        parser.error("PostgreSQL controls require postgres")
    if (args.pg_layout or args.passage_pilot) and (
        not pdf_migration or args.pdf_models
    ):
        parser.error("pilot and bulk builds require frozen PDF vectors")
    if args.passage_pilot and manifest["counts"]["b_rows"] <= 250000:
        parser.error("pilot requires the full passage inventory")
    a_inputs = args.corpus / "a" if pdf_migration else args.corpus
    b_inputs = args.corpus / "b" if pdf_migration else args.corpus
    a_dim = len(next(chunk_rows(a_inputs))["a"])
    b_dim = (
        len(next(chunk_rows(b_inputs))["b"])
        if not (args.original_only or args.retrieval_only)
        else None
    )
    a_modes = ("dense",) if pdf_migration else ("lexical", "dense", "hybrid")
    traffic_mode = "dense" if pdf_migration else "hybrid"
    prefix = "archive" + uuid.uuid4().hex[:10]
    schemas = {}

    def build(g):
        if args.engine == "antfly":
            cls = TenantTables if tenant_tables and g == "b" else Antfly
            return cls(
                args.endpoint,
                prefix + g,
                "write" if pdf_migration or g == "b" else "full_index",
                access="basic" if args.access == "default" else args.access,
            )
        if args.engine == "opensearch":
            return OpenSearch(args.endpoint, prefix + g, policy=args.access == "dls")
        if args.engine == "vespa":
            return Vespa(args.endpoint, prefix + g, schemas)
        if args.engine == "postgres":
            if args.pg_layout:
                from postgres_partition_serving import MigrationPg

                engine = MigrationPg(
                    args.endpoint,
                    prefix + g,
                    partitioned=args.pg_layout == "partitioned",
                )
            else:
                engine = Pg(args.endpoint, prefix + g)
                engine.match_any_lexeme = args.pg_any_lexeme
            resources.callback(engine.close)
            return engine
        return Lance(args.endpoint, prefix + g)

    a, b = build("a"), None if args.retrieval_only else build("b")
    samples = None
    lifecycle_result = {}
    if args.lifecycle:
        import lifecycle

        samples = []
        begin = lifecycle.counters(args.lifecycle_container)
    a_started = time.monotonic()
    if pdf_migration and isinstance(a, Antfly):
        a.create(a_dim, evolved=True)
    else:
        a.create(a_dim)
        if pdf_migration:
            a.evolve()

    phase_costs = {"a": Counter(), "b": Counter()}

    def source(g):
        if args.pdf_models:
            if not pdf_migration or not args.pdf_refs:
                raise ValueError("live PDF migration requires pinned sources")
            from pdf_pipeline import live_rows

            return live_rows(
                g,
                args.pdf_models,
                args.pdf_refs,
                args.replay_catalog,
                manifest,
                args.workload,
                phase_costs[g],
                args.application_reader,
            )
        return None

    def write_progress(generation, expected):
        last = 0.0

        def record(count):
            nonlocal last
            now = time.monotonic()
            if count == expected or now - last >= 30:
                publish(
                    args.out / f"{generation}-write-progress.json",
                    {"acknowledged_rows": count, "expected_rows": expected},
                )
                last = now

        return record

    cached_pdf = pdf_migration and not args.pdf_models
    report_a = write_progress("a", manifest["counts"]["a_rows"]) if cached_pdf else None
    expected_b = (
        (250000 if args.passage_pilot else manifest["counts"]["b_rows"])
        if pdf_migration
        else None
    )
    report_b = write_progress("b", expected_b) if cached_pdf else None
    count = load(
        a,
        a_inputs,
        "a",
        pdf_migration,
        live_rows=source("a"),
        progress=report_a,
        write_samples=samples,
    )
    a.finish()
    if pdf_migration:
        if count != manifest["counts"]["a_rows"]:
            raise ValueError("page-image row count disagrees with the frozen inventory")
        wait_for_indexed_rows(a, count, "A")
    if args.lifecycle:
        wait_for_indexed_rows(a, count, "A")
    a_build_seconds = time.monotonic() - a_started
    boundary(args, "initial_ready")
    if args.original_only:
        wait_for_indexed_rows(a, count, "A")
        results = replay(a, "a", queries, args, "original", gold)
        (args.out / "result.json").write_text(
            json.dumps(
                {
                    "engine": args.engine,
                    "source": manifest,
                    "rows_per_generation": count,
                    "k": args.k,
                    "depth": args.depth,
                    "results": results,
                },
                indent=2,
            )
        )
        return
    results = (
        {}
        if args.retrieval_only
        else replay(a, "a", queries, args, "initial", gold, modes=a_modes)
    )

    def populate():
        if (
            a.populate_retention()
            if isinstance(a, Lance)
            else load(a, a_inputs, "a", True)
        ) != count:
            raise ValueError("schema evolution row count changed")
        if not isinstance(a, Lance):
            a.finish()

    if args.lifecycle:
        loaded = lifecycle.counters(args.lifecycle_container)
        evolved_started, evolved_finished, indexed, traffic_result = lifecycle.evolve(
            a, args, queries, gold, count, populate
        )
        evolved = lifecycle.counters(args.lifecycle_container)
        publish(args.out / "insert-seconds.json", samples)
        lifecycle_result["lifecycle"] = dict(
            initial_resources=lifecycle.difference(begin, loaded),
            evolution_resources=lifecycle.difference(loaded, evolved),
            initial_rows_per_s=count / a_build_seconds,
            initial_batch_size=2048 if isinstance(a, Lance) else 128,
            initial_batches=len(samples),
            initial_write_ms=lifecycle.distribution(samples),
            concurrent=traffic_result,
            measurement_scope="embedded process"
            if isinstance(a, Lance)
            else "server cgroup",
        )
    elif not pdf_migration:
        evolved_started = time.monotonic()
        a.evolve()
        populate()
    if args.retrieval_only and not args.lifecycle:
        evolved_finished = time.monotonic()
        wait_for_indexed_rows(a, count, "A")
        indexed = time.monotonic()
    results.update(
        replay(a, "a", queries, args, "after-schema-change", gold, modes=a_modes)
    )
    if args.retrieval_only:
        from dataset import sha256_file

        if args.lifecycle:
            lifecycle_result["lifecycle"]["query_resources"] = lifecycle.difference(
                evolved, lifecycle.counters(args.lifecycle_container)
            )
        paths = [
            args.corpus / "manifest.json",
            args.corpus / "queries.json",
            args.workload / "judgments.json",
        ]
        paths += (
            [args.corpus / "chunks.jsonl"]
            if (args.corpus / "chunks.jsonl").exists()
            else sorted((args.corpus / "documents").glob("*.jsonl"))
        )
        digest = hashlib.sha256()
        for path in paths:
            digest.update(bytes.fromhex(sha256_file(path)))
        if args.lifecycle:
            # Count the same logical input independently of the engine wire format.
            class ByteCounter:
                size = 0

                def insert(self, rows):
                    for row in rows:
                        metadata = {k: v for k, v in row.items() if k != "vec"}
                        self.size += len(
                            json.dumps(
                                metadata, ensure_ascii=False, separators=(",", ":")
                            ).encode()
                        ) + 4 * len(row["vec"])

            counter = ByteCounter()
            if load(counter, a_inputs, "a", False) != count:
                raise ValueError("logical byte count differs")
            lifecycle_result["lifecycle"]["initial_logical_bytes"] = counter.size
        publish(
            args.out / "retrieval.json",
            dict(
                engine=args.engine,
                access=args.access,
                postgres_any_lexeme=args.pg_any_lexeme,
                rows=count,
                k=args.k,
                depth=args.depth,
                input_sha256=digest.hexdigest(),
                **lifecycle_result,
                load_seconds=dict(
                    initial_create_load_finish=a_build_seconds,
                    schema_change_and_population=evolved_finished - evolved_started,
                    indexed_count_wait=indexed - evolved_finished,
                    total_to_indexed_count=indexed - a_started,
                ),
                results=results,
            ),
        )
        if args.lifecycle:
            lifecycle.verify(a, args, queries, gold, count)
        return int(any(cell["quality"]["ineligible"] for cell in results.values()))
    results.update(replay(a, "a", queries, args, "original", gold, modes=a_modes))
    probes = [q for q in queries if q["phase"] == "after-schema-change"]
    if not 1 <= args.readiness_probe_ordinal <= len(probes):
        raise ValueError("readiness probe outside evolved workload")
    probe = probes[args.readiness_probe_ordinal - 1]
    for channel in ("dense",) if pdf_migration else ("lexical", "dense"):
        a_ranks = json.loads(
            (args.out / f"a-after-schema-change-{channel}.json").read_text()
        )
        if not a_ranks[probe["id"]]:
            raise ValueError(f"chosen readiness probe already empty on A ({channel})")
    eligible = {q["id"]: set(gold[q["id"]]["eligible"]) for q in probes}

    def journal(name):
        return (
            (args.out / name).open("x", buffering=1)
            if cached_pdf
            else nullcontext(None)
        )

    def traffic(start, limit=None):
        filename = (
            "baseline-reads.jsonl" if limit is not None else "migration-reads.jsonl"
        )
        with journal(filename) as reads:
            return scheduled_reads(
                a,
                probes,
                gold,
                args,
                traffic_mode,
                start,
                window,
                limit,
                compact=pdf_migration,
                journal=reads,
            )

    if args.restart_container:
        from passage_recovery import counters

        boundary(args, "before_replacement")
        before_schedule = counters(args.restart_container)
    with (
        arrival_window() as window,
        ThreadPoolExecutor(1) as pool,
        journal("b-acknowledgments.jsonl") as acks,
    ):
        baseline = traffic(time.monotonic(), len(probes))
        start = time.monotonic()
        model_metrics = {
            "model_batches": 0,
            "model_seconds": 0.0,
            "embedded_chunks": 0,
            "write_batches": 0,
            "write_call_seconds": 0.0,
        }
        progress = []
        write_samples = [] if args.restart_container else None

        def record_b(count):
            point = [time.monotonic() - start, count]
            progress.append(point)
            if acks is not None:
                acks.write(json.dumps(point) + "\n")
            if report_b:
                report_b(count)

        scheduled = 0
        future = pool.submit(traffic, start)
        try:
            if isinstance(b, Antfly):
                b.create(b_dim, evolved=True)
            else:
                b.create(b_dim)
                b.evolve()
            with (
                (args.out / "b-batches.jsonl").open("x", buffering=1)
                if args.b_batch_size
                else nullcontext()
            ) as batch_log:
                completed = load(
                    b,
                    b_inputs,
                    "b",
                    True,
                    models=args.migration_models,
                    live_rows=source("b"),
                    metrics=model_metrics,
                    replacement=manifest.get("embedding_b", MIGRATION_EMBEDDER),
                    batch_size=args.b_batch_size,
                    batch_log=batch_log,
                    write_samples=write_samples,
                    progress=record_b,
                    row_limit=expected_b if args.passage_pilot else None,
                )
            if not pdf_migration:
                expected_b = count
            if completed != expected_b:
                raise ValueError("B row acknowledgment count mismatch")
            writes = time.monotonic() - start
            b.finish()
            counts = wait_for_indexed_rows(b, expected_b, "B")
            observations(
                b,
                probe,
                "b",
                traffic_mode,
                args.depth,
                args.k,
                eligible[probe["id"]],
                require_hits=True,
            )
            elapsed = time.monotonic() - start
            scheduled = math.ceil(elapsed * args.qps)
        finally:
            window.close(scheduled)
            observed = future.result()
    observed = [row for row in observed if row["slot"] < scheduled]
    switch = time.monotonic()
    active, encoder = b, "b"
    first_hits = observations(
        active,
        probe,
        encoder,
        traffic_mode,
        args.depth,
        args.k,
        eligible[probe["id"]],
        require_hits=True,
    )
    cutover = time.monotonic() - switch
    receipt = {
        "engine": args.engine,
        "source": manifest,
        "rows_per_generation": count,
        "k": args.k,
        "depth": args.depth,
        "qps": args.qps,
        "b_load_seconds": elapsed,
        "b_writes_complete_seconds": writes,
        "b_ready_seconds": elapsed,
        "b_indexed_counts": counts,
        "cutover_request_seconds": switch - start,
        "cutover_complete_seconds": switch - start + cutover,
        "cutover_seconds": cutover,
        "access": args.access,
        "readiness_probe_ordinal": args.readiness_probe_ordinal,
        "cutover_probe": {"id": probe["id"], "pages": first_hits, "encoder": encoder},
        "migration_write_barrier": "write"
        if args.engine == "antfly"
        else "adapter default",
        "baseline_traffic": baseline,
        "traffic_protocol": TRAFFIC_PROTOCOL,
        "traffic_concurrency": MAX_INFLIGHT_READS,
        "traffic": observed,
        "acknowledged_rows_over_time": progress,
        "model_metrics": model_metrics,
        "scheduled_arrivals": scheduled,
        "results": results,
        "migration": (
            "shared B inference, checked against frozen vectors"
            if args.migration_models
            else "precomputed B load"
        )
        + "; controller selects generation",
    }
    if args.restart_container:
        receipt["write_samples_seconds"] = write_samples
        receipt["resource_window"] = {
            "before_baseline": before_schedule,
            "after_cutover": counters(args.restart_container),
        }
    if isinstance(a, Pg):
        receipt["postgres_reader_sessions_per_tenant"] = a.reader_pool_size
    if args.engine == "postgres":
        receipt.update(
            postgres_layout=args.pg_layout or "online",
            postgres_any_lexeme=b.match_any_lexeme,
        )
    if args.passage_pilot:
        receipt.update(
            pilot=True, scope="first 250000 B rows, exclude from corpus results"
        )
    if args.b_batch_size:
        receipt["b_batch_size"] = args.b_batch_size
        receipt["after_last_ack_seconds"] = elapsed - writes
    if cached_pdf:
        receipt["input_mode"] = "frozen-pdf-vectors-v1"
    if args.pdf_models:
        receipt["migration"] = (
            "live remote PDF fetch, extraction, chunking, embedding and indexing; application cutover"
        )
        receipt["application_stage_counts"] = phase_costs
    if pdf_migration:
        receipt.pop("rows_per_generation")
        receipt.update(
            a_rows=count,
            b_rows=completed,
            a_build_seconds=a_build_seconds,
            serving_channel=traffic_mode,
        )
    if cached_pdf:
        # The journals already contain every observed read and acknowledgment.
        # Save the measurement window before a slow or interrupted ranking replay.
        publish(
            args.out / "cutover-measurements.json",
            {
                key: receipt[key]
                for key in (
                    "engine",
                    "traffic_protocol",
                    "qps",
                    "scheduled_arrivals",
                    "a_rows",
                    "b_rows",
                    "a_build_seconds",
                    "b_writes_complete_seconds",
                    "b_ready_seconds",
                    "b_indexed_counts",
                    "cutover_seconds",
                    "cutover_complete_seconds",
                    "cutover_probe",
                    "model_metrics",
                )
            },
        )
    boundary(args, "cutover")
    if args.passage_pilot:
        # Exercise all channels and authorization without scoring a partial corpus.
        for q in probes[:8]:
            observations(b, q, "b", "hybrid", args.depth, args.k, eligible[q["id"]])
    else:
        results.update(replay(b, "b", queries, args, "after-schema-change", gold))
    if pdf_migration and not args.passage_pilot:
        results.update(replay(b, "b", queries, args, "original", gold))
    if args.postgres_lexical_control:
        a.match_any_lexeme = True
        receipt["postgres_lexical_sensitivity"] = replay(
            a,
            "a",
            queries,
            args,
            "after-schema-change",
            gold,
            modes=("lexical", "hybrid"),
            suffix="-any-lexeme",
        )
    if isinstance(b, Antfly):
        receipt["antfly_evolved_schema"] = b.schema(evolved=True)
    if isinstance(b, TenantTables):
        receipt["antfly_b_layout"] = "tenant-tables"
        receipt["antfly_b_tenant_rows"] = b.acknowledged
    if args.restart_container:
        from passage_recovery import restart

        def verify_probe():
            return [
                observations(
                    db,
                    probe,
                    g,
                    "dense",
                    args.depth,
                    args.k,
                    eligible[probe["id"]],
                    require_hits=True,
                )
                for db, g in ((a, "a"), (b, "b"))
            ]

        if getattr(args, "fixed_memory_passes", 0):
            from serving_memory import repeat_fixed

            repeat_fixed(args, queries, gold, b, observations)
        boundary(args, "before_restart")
        receipt["recovery"] = restart(
            args.restart_container, (a, b), (count, completed), verify_probe
        )
        boundary(args, "recovered")
    publish(args.out / ("pilot.json" if args.passage_pilot else "result.json"), receipt)
    if args.profile_latency:
        profile_latency_probes(args.out, results, queries, {"a": a, "b": b}, args.depth)
    missed = max(0, receipt["scheduled_arrivals"] - len(observed))
    invalid_read = bool(
        (
            args.restart_container
            and not all(receipt["recovery"]["ordered_page_matches"])
        )
        or any(r.get("ineligible") for r in baseline + observed)
        or any(r.get("quality", {}).get("ineligible") for r in results.values())
    )
    # A missed arrival still fails qualification. Keep the warm diagnostic
    # available when the recovered indexes passed visibility and restart checks.
    failed = bool(
        missed or invalid_read or any(r.get("error") for r in baseline + observed)
    )
    if (
        getattr(args, "postcutover_effort", False)
        or getattr(args, "serving_memory", False)
        or getattr(args, "repeat_default", False)
    ) and not invalid_read:
        from postcutover_effort import run_diagnostic

        run_diagnostic(b, queries, gold, args, observations)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
