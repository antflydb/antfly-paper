"""Optional matched Antfly diagnostics. Keep all samples on the trial host."""

import http.client
import itertools
import json
import re
import subprocess
import time

WAL = ("chunks", "nodes", "pool", "pooled_nodes", "replay", "retained")
SLICES = (
    "dense.source_payload_state",
    "dense.search_working_set",
    "lsm.block_table_cache",
    "dense.apply_working_set",
    "dense.vector_block_build_working_set",
    "dense_repair.working_set",
    "hbc.node_metadata_cache",
    "derived.replay_window",
    "full_text.pending_segments",
    "full_text.segment_residency",
    "full_text.build_working_set",
    "text_merge.buffers",
    "lsm.in_memory_state",
    "lsm.wal_retention",
    "lsm.compaction_work",
)
DENSE_MEMORY = (
    "ordinal_forward",
    "ordinal_reverse",
    "ordinal_limit",
    "hot_posting",
    "idle_workspace",
    "probe_live",
    "probe_small",
    "probe_medium",
    "probe_large",
    "probe_sampled",
    "probe_idle_resident",
)
DOMAINS = ("construction", "checkpoint", "query")
ORIGINS = (
    "other",
    "ingestion",
    "dense_replay",
    "text_replay",
    "checkpoint",
    "query",
    "lsm_read",
    "source",
)
POLICY_EVENTS = (
    "high_memory",
    "high_io",
    "low_occupancy",
    "no_stall",
    "low_faults",
    "unavailable",
    "transient_scan",
    "transient_first",
    "reuse",
    "ramp_admit",
    "trim_busy",
    "trim_recent_write",
    "trim_replay",
    "trim_io",
    "trim_paced",
    "trim_below",
    "trim_budget",
    "trim_miss",
    "trim_released",
    "smaller_window",
)
GAUGES = {
    **{
        f"antfly_probe_{size}_{origin}_bytes": f"probe_{size}.{origin}"
        for origin in ORIGINS
        for size in ("medium", "large")
    },
    "antfly_probe_unclassified_bytes": "probe_unclassified",
    **{
        f'antfly_resource_budgeted_live_bytes{{slice="{s}"}}': "requested." + s
        for s in SLICES
    },
    **{
        f"antfly_scratch_{s}{suffix}_bytes": f"scratch_{s}{suffix}"
        for s in DOMAINS
        for suffix in ("", "_peak")
    },
    "antfly_posting_live_blob_bytes": "posting_live_blob",
    **{f'antfly_resource_used_bytes{{slice="{s}"}}': s for s in SLICES},
    **{f"antfly_dense_serving_wal_{k}_bytes": k for k in WAL},
    **{f"antfly_dense_{k}_bytes": k for k in DENSE_MEMORY},
    "antfly_lsm_cache_used_bytes": "lsm_cache",
    "antfly_lsm_cache_data_block_used_bytes": "lsm_data",
    "antfly_resource_host_memory_used_bytes": "charged",
    "antfly_resource_post_ingest_read_trim_bytes": "trim_total",
    "antfly_full_text_heap_segment_bytes": "text_heap",
    "antfly_process_malloc_allocated_bytes": "malloc_allocated",
    "antfly_process_malloc_zone_bytes": "malloc_reserved",
}
ACTIVITY = {
    **{f"antfly_memory_{event}_total": event for event in POLICY_EVENTS},
    "antfly_cache_admission_level": "admission_level",
    **{
        f"antfly_scratch_{s}_{suffix}_total": f"scratch_{s}_{suffix}"
        for s in DOMAINS
        for suffix in ("admitted", "denied", "overflow")
    },
    **{
        "antfly_" + k: k
        for k in (
            "posting_live_roots",
            "posting_live_overlays",
            "posting_superseded_generations",
            "file_cache_pressured",
            "file_cache_major_faults_per_second",
            "file_cache_refaults_per_second",
        )
    },
}
COUNTERS = {
    **ACTIVITY,
    "antfly_dense_probe_enabled": "probe_enabled",
    "antfly_dense_ordinal_bypasses_total": "ordinal_bypasses",
}
REQUIRED = set(WAL) | {"RssAnon", "VmRSS", "anon", "file"}
BYTES = set(GAUGES.values()) | REQUIRED | {"RssFile"}
PHASES = (
    "initial_ready",
    "before_replacement",
    "cutover",
    "lexical",
    "dense",
    "hybrid",
    "before_restart",
    "recovered",
    "repeat-1",
    "repeat-2",
    "repeat-3",
)

# Emitted at sampled text batches. Read after timing, without exporting a
# log line, arbitrary field name, or document identifier. These series
# need not coincide with each other or with a phase-boundary scrape.
POSTING = re.compile(
    rb"antfly_bench_posting_memory roots=(\d+) overlays=(\d+) "
    rb"value_blob_bytes=(\d+) hot_leaf_bytes=(\d+)\s*$"
)
HBC = re.compile(
    rb"antfly_bench_hbc_memory nodes=(\d+) quantized=(\d+) vectors=(\d+) "
    rb"metadata=(\d+) pinned=(\d+) accounted=(\d+)\s*$"
)


def batch_counters(lines):
    result = {}
    for line in lines:
        if b"antfly_bench_" not in line:
            continue
        if line.lstrip().startswith(b"{"):
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            message = record.get("msg", record.get("message"))
            if not isinstance(message, str):
                continue
            line = message.encode()
        if match := POSTING.search(line):
            name, fields = (
                "posting",
                ("roots", "overlays", "value_blob_bytes", "hot_leaf_bytes"),
            )
        elif match := HBC.search(line):
            name, fields = (
                "hbc",
                ("nodes", "quantized", "vectors", "metadata", "pinned", "accounted"),
            )
        else:
            continue
        point = dict(zip(fields, map(int, match.groups()), strict=True))
        series = result.setdefault(name, dict(samples=0, maxima=point.copy()))
        series["samples"] += 1
        series["last"] = point
        for key, value in point.items():
            series["maxima"][key] = max(series["maxima"][key], value)
    return result


def collect_batch_counters(container):
    with subprocess.Popen(
        ["docker", "logs", container], stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as logs:
        result = batch_counters(logs.stdout)
        if logs.wait():
            raise RuntimeError("failed to collect diagnostic batch counters")
    return result


def check_wal(point):
    # Live slots belong to the pool and must not be counted a second time.
    if not set(WAL).issubset(point):
        raise ValueError("incomplete serving WAL metrics")
    if point["pooled_nodes"] > point["pool"] or point["retained"] != sum(
        point[k] for k in ("chunks", "nodes", "pool", "replay")
    ):
        raise ValueError("inconsistent serving WAL total")


def parse_gauges(text):
    # Only fixed aggregate series. Never write a whole metrics response.
    result = {}
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        key = GAUGES.get(name) or COUNTERS.get(name)
        if key is None:
            continue
        if key in result or not re.fullmatch("[0-9]+", value):
            raise ValueError("invalid serving gauge " + key)
        result[key] = int(value)
    check_wal(result)
    if result.get("probe_enabled", 0) not in (0, 1):
        raise ValueError("invalid allocation probe state")
    if result.get("probe_idle_resident", 0) > result.get("probe_sampled", 0):
        raise ValueError("inconsistent allocation sample")
    return result


def sample(container):
    """Resolve the loopback binding again after a Docker restart."""

    def docker(*args):
        return subprocess.check_output(
            ["docker", *args], text=True, timeout=5, stderr=subprocess.DEVNULL
        ).strip()

    start = time.time_ns()
    address = docker("port", container, "4200/tcp")
    if not re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", address):
        raise ValueError("unexpected metrics binding")
    client = http.client.HTTPConnection(address, timeout=5)
    try:
        client.request("GET", "/metrics")
        response = client.getresponse()
        limit = 8 * 1024**2
        body = response.read(limit + 1)
        if response.status != 200 or len(body) > limit:
            raise ValueError("unavailable or oversized metrics response")
        gauges = parse_gauges(body.decode())
    finally:
        client.close()
    resident = resident_bytes(docker, container)
    return dict(start_ns=start, end_ns=time.time_ns(), **resident, **gauges)


def resident_bytes(docker, container):
    raw = docker(
        "exec", container, "cat", "/proc/1/status", "/sys/fs/cgroup/memory.stat"
    )
    resident = {}
    for line in raw.splitlines():
        if match := re.fullmatch(r"(RssAnon|VmRSS|RssFile):\s+([0-9]+) kB", line):
            resident[match[1]] = int(match[2]) * 1024
        elif match := re.fullmatch(
            r"(anon|file|pgmajfault|workingset_refault_file) (\d+)", line
        ):
            resident[match[1]] = int(match[2])
    if not {"RssAnon", "VmRSS", "anon", "file"} <= resident.keys():
        raise ValueError("missing process or cgroup residency")
    return resident


def boundary(args, phase):
    if getattr(args, "phase_io", False):
        # This process does not expose the metrics endpoint. Sample only at
        # phase boundaries outside the timed requests. Counters reset at restart.
        from lifecycle import counters
        from passage_recovery import docker

        point = dict(
            phase=phase,
            start_ns=time.time_ns(),
            **resident_bytes(docker, args.restart_container),
            **counters(args.restart_container),
            end_ns=time.time_ns(),
        )
        with (args.out / "phase-io.jsonl").open("a") as out:
            print(json.dumps(point), file=out)
    if not getattr(args, "serving_memory", False):
        return
    if phase not in PHASES:
        raise ValueError("unrecognized measurement phase")
    point = sample_boundary(args)
    with (args.out / "serving-memory.jsonl").open("a") as out:
        print(json.dumps(dict(phase=phase, **point)), file=out)


def sample_boundary(args):
    # Bound retries outside timed passes. This also handles a stale port
    # binding immediately after restart and a concurrent pool resize.
    for attempt in range(3):
        try:
            return sample(args.restart_container)
        except (
            OSError,
            http.client.HTTPException,
            subprocess.SubprocessError,
            ValueError,
        ):
            if attempt == 2:
                raise
            time.sleep(0.5)


def fixed_phases(count):
    if type(count) is not int or not 1 <= count <= 4:
        raise ValueError("invalid fixed pass count")
    yield "start", None
    for i in range(1, count + 1):
        for mode in ("dense", "hybrid"):
            yield f"{mode}-{i}", mode


def repeat_fixed(args, queries, gold, engine, observe):
    """Outside timed passes, before restarting. Never retain extra result lists."""
    from lifecycle import counters, difference, distribution

    selected = [q for q in queries if q["phase"] == "after-schema-change"]
    ids = {q["id"] for q in selected}
    if not selected or len(ids) != len(selected):
        raise ValueError("invalid fixed query cohort")
    references = {}
    for mode in ("dense", "hybrid"):
        path = args.out / f"b-after-schema-change-{mode}.json"
        references[mode] = json.loads(path.read_text())
        if set(references[mode]) != ids:
            raise ValueError("missing fixed reference rankings")
    with (args.out / "fixed-memory.jsonl").open("x") as output:
        for phase, mode in fixed_phases(args.fixed_memory_passes):
            work = {}
            if mode:
                times = []
                before = counters(args.restart_container)
                for q in selected:
                    start = time.monotonic()
                    pages = observe(
                        engine,
                        q,
                        "b",
                        mode,
                        args.depth,
                        args.k,
                        set(gold[q["id"]]["eligible"]),
                    )
                    times.append(time.monotonic() - start)
                    if pages != references[mode][q["id"]]:
                        raise ValueError("fixed memory replay changed ordered results")
                io = difference(before, counters(args.restart_container))
                work = dict(
                    queries=len(times),
                    latency_ms=distribution(times),
                    read_ops=io["read_ops"],
                    read_bytes=io["read_bytes"],
                )
            point = sample_boundary(args)
            print(
                json.dumps(dict(phase=phase, **point, **work)), file=output, flush=True
            )


def fixed_report(rankings, count, probe=False):
    rows = (rankings / "fixed-memory.jsonl").read_text().splitlines()
    result = {}
    last = 0
    for (phase, _), raw in zip(fixed_phases(count), rows, strict=True):
        row = json.loads(raw)
        if row.get("phase") != phase:
            raise ValueError("invalid fixed pass order")
        if probe and (
            row.get("probe_enabled") != 1
            or not row.get("probe_sampled")
            or not row.get("probe_live")
        ):
            raise ValueError("missing live linked owner measurement")
        result[phase] = checked_point(row, last)
        last = row["end_ns"]
    return result


def fixed_work(rankings, count):
    """Keep timed work separate from byte gauges and the original scoring pass."""
    import math

    phases = fixed_phases(count)
    rows = (rankings / "fixed-memory.jsonl").read_text().splitlines()
    result = {}
    for (phase, mode), raw in zip(phases, rows, strict=True):
        row = json.loads(raw)
        if row["phase"] != phase:
            raise ValueError("unexpected fixed pass")
        item = {}
        if "ordinal_bypasses" in row:
            item["ordinal_bypasses"] = row["ordinal_bypasses"]
        if mode:
            if row["queries"] != 408:
                raise ValueError("incomplete fixed query cohort")
            item.update({k: row[k] for k in ("read_ops", "read_bytes", "queries")})
        if any(type(v) is not int or v < 0 for v in item.values()):
            raise ValueError("invalid fixed counters")
        if mode:
            times = {k: row["latency_ms"][k] for k in ("p50", "p95", "p99", "p100")}
            if not all(
                type(v) in (float, int) and math.isfinite(v) and v > 0
                for v in times.values()
            ) or sorted(times.values()) != list(times.values()):
                raise ValueError("invalid fixed timings")
            item["latency_ms"] = times
        result[phase] = item
    return result


def checked_point(row, last):
    point = {k: row[k] for k in BYTES if k in row}
    if (
        not REQUIRED <= point.keys()
        or any(type(v) is not int or v < 0 for v in point.values())
        or any(type(row.get(k)) is not int for k in ("start_ns", "end_ns"))
        or not last < row["start_ns"] <= row["end_ns"]
    ):
        raise ValueError("invalid memory sample")
    check_wal(point)
    # The historical report expresses all other fields in bytes. Keep counts
    # and rates in a separate object. Old receipts need no synthetic zeros.
    activity = {k: row[k] for k in ACTIVITY.values() if k in row}
    if (
        any(type(x) is not int or x < 0 for x in activity.values())
        or activity.get("file_cache_pressured", 0) > 1
        or activity.get("admission_level", 0) > 4
    ):
        raise ValueError("invalid scratch or pressure measurement")
    if activity:
        point["activity"] = activity
    return point


def ingest_report(path, expected):
    """Return simultaneous counters at peak RSS, not sums of independent peaks."""
    samples = unavailable = last = previous_rows = 0
    peak = None
    for line in path.read_text().splitlines():
        row = json.loads(line)
        if row == {"unavailable": True}:
            unavailable += 1
            continue
        point = checked_point(row, last)
        rows = row.get("rows")
        if type(rows) is not int or not previous_rows <= rows <= expected:
            raise ValueError("invalid replacement progress")
        samples += 1
        previous_rows = rows
        last = row["end_ns"]
        if peak is None or point["RssAnon"] > peak["bytes"]["RssAnon"]:
            activity = point.pop("activity", None)
            peak = {"rows": rows, "bytes": point}
            if activity:
                peak["activity"] = activity
            if coverage := allocation_coverage(point):
                peak["allocation_coverage"] = coverage
    if not samples:
        raise ValueError("no usable replacement samples")
    return dict(samples=samples, unavailable=unavailable, peak_anonymous=peak)


def report(rankings):
    """Limit exported values to verified counters and fixed phase labels."""
    records = [
        json.loads(s)
        for s in (rankings / "serving-memory.jsonl").read_text().splitlines()
    ]
    if [r["phase"] for r in records] != list(PHASES):
        raise ValueError("missing or reordered memory boundary")
    result = {}
    last = 0
    for row in records:
        result[row["phase"]] = checked_point(row, last)
        last = row["end_ns"]
    return result


def allocation_coverage(point):
    """Distinguish unspecific scopes from addresses missing from the probe."""
    sizes = ("medium", "large")
    scoped = [f"probe_{size}.{origin}" for size in sizes for origin in ORIGINS]
    if (
        not {*scoped, "probe_medium", "probe_large", "probe_unclassified"}
        <= point.keys()
    ):
        return None
    total = point["probe_medium"] + point["probe_large"]
    if not total:
        return None
    other = sum(point[f"probe_{size}.other"] for size in sizes)
    classified = sum(point[key] for key in scoped)
    named = classified - other
    missing = point["probe_unclassified"]
    gap = total - classified - missing
    # Counters are read independently. An inconsistent snapshot must not
    # appear to have perfect coverage after rounding or clamping.
    return {
        "medium_and_large_bytes": total,
        "named_scope_bytes": named,
        "other_scope_bytes": other,
        "unclassified_bytes": missing,
        "sampling_gap_bytes": gap,
        "named_fraction": None if gap else named / total,
    }


def allocation_changes(serving):
    """Net requested bytes by allocating scope within one process lifetime."""
    # Counters come from individual atomic loads. Report their signed
    # difference from the independently sampled totals, without assigning
    # sampling skew or an overflowing address table to a specific scope.
    sizes = ("medium", "large")
    keys = tuple(f"probe_{size}.{origin}" for origin in ORIGINS for size in sizes)
    required = (
        *keys,
        "probe_medium",
        "probe_large",
        "probe_unclassified",
        "probe_small",
        "probe_live",
    )
    changes = {}
    series = serving.get("serving_memory_bytes", {})
    fixed = serving.get("fixed_memory_bytes", {})
    for order in (
        (
            "before_replacement",
            "cutover",
            "lexical",
            "dense",
            "hybrid",
            *fixed,
            "before_restart",
        ),
        ("recovered", "repeat-1", "repeat-2", "repeat-3"),
    ):
        for start, end in itertools.pairwise(order):
            a, b = (series.get(label, fixed.get(label, {})) for label in (start, end))
            if any(
                not set(required) <= row.keys() or not row["probe_live"]
                for row in (a, b)
            ):
                continue
            delta = {k: b[k] - a[k] for k in required}
            total = delta["probe_medium"] + delta["probe_large"]
            changes[end] = dict(
                since=start,
                live_bytes=delta["probe_live"],
                small_bytes=delta["probe_small"],
                medium_and_large_bytes={
                    origin: sum(delta[f"probe_{size}.{origin}"] for size in sizes)
                    for origin in ORIGINS
                },
                unclassified_bytes=delta["probe_unclassified"],
                scope_sampling_gap_bytes=total
                - sum(delta[k] for k in keys)
                - delta["probe_unclassified"],
                size_sampling_gap_bytes=delta["probe_live"]
                - delta["probe_small"]
                - total,
            )
    return changes


def separate_activity(serving, settings):
    # Split before consumers scale all byte gauges to MiB. Counters can reset
    # at restart. Only a positive sample is evidence of admission.
    measurements = {}
    for prefix in ("serving", "fixed"):
        samples = serving.get(prefix + "_memory_bytes", {})
        activity = {
            phase: point.pop("activity")
            for phase, point in samples.items()
            if "activity" in point
        }
        if activity:
            serving[prefix + "_memory_activity"] = activity
            measurements.update(activity)
    coverage = {
        name: result
        for section in ("serving_memory_bytes", "fixed_memory_bytes")
        for name, row in serving.get(section, {}).items()
        if (result := allocation_coverage(row))
    }
    if coverage:
        serving["allocation_coverage"] = coverage
    if changes := allocation_changes(serving):
        serving["requested_allocation_changes"] = changes
    observations = {}
    for domain in DOMAINS:
        if not (
            settings.get("ANTFLY_EXPERIMENT_PHASE_SCRATCH")
            or settings.get("ANTFLY_EXPERIMENT_" + domain.upper() + "_SCRATCH")
        ):
            continue
        key = f"scratch_{domain}_admitted"
        counts = [sample[key] for sample in measurements.values() if key in sample]
        observations[domain] = (
            "admitted" if any(counts) else "unexercised" if counts else "unmeasured"
        )
    if observations:
        serving["scratch_evidence"] = observations
    # Require observed decisions. The instantaneous pressure gauge may
    # have returned to zero by cutover. Never infer use from the CLI alone.
    evidence = {}
    for switch, keys in (
        ("TRANSIENT_ADMISSION", ("transient_scan", "transient_first")),
        ("IO_PRESSURE", ("high_io",)),
        ("FLEX_REPLAY", ("smaller_window",)),
    ):
        if not settings.get("ANTFLY_EXPERIMENT_" + switch):
            continue
        counts = [
            sample[key]
            for sample in measurements.values()
            for key in keys
            if key in sample
        ]
        evidence[switch.lower()] = (
            "observed" if any(counts) else "unexercised" if counts else "unmeasured"
        )
    if evidence:
        serving["policy_evidence"] = evidence
