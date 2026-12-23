"""Optional matched Antfly diagnostics. Keep all samples on the trial host."""

import http.client
import json
import re
import subprocess
import time

WAL = ("chunks", "nodes", "pool", "pooled_nodes", "replay", "retained")
SLICES = (
    "dense.source_payload_state",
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
GAUGES = {
    **{f'antfly_resource_used_bytes{{slice="{s}"}}': s for s in SLICES},
    **{f"antfly_dense_serving_wal_{k}_bytes": k for k in WAL},
    "antfly_lsm_cache_used_bytes": "lsm_cache",
    "antfly_lsm_cache_data_block_used_bytes": "lsm_data",
    "antfly_resource_host_memory_used_bytes": "charged",
    "antfly_resource_post_ingest_read_trim_bytes": "trim_total",
    "antfly_full_text_heap_segment_bytes": "text_heap",
    "antfly_process_malloc_allocated_bytes": "malloc_allocated",
    "antfly_process_malloc_zone_bytes": "malloc_reserved",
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
        if name not in GAUGES:
            continue
        key = GAUGES[name]
        if key in result or not re.fullmatch("[0-9]+", value):
            raise ValueError("invalid serving gauge " + key)
        result[key] = int(value)
    check_wal(result)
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
    return dict(start_ns=start, end_ns=time.time_ns(), **resident, **gauges)


def boundary(args, phase):
    if not getattr(args, "serving_memory", False):
        return
    if phase not in PHASES:
        raise ValueError("unrecognized measurement phase")
    # Bound retries outside timed passes. This also handles a stale port
    # binding immediately after restart and a concurrent pool resize.
    for attempt in range(3):
        try:
            point = sample(args.restart_container)
            break
        except (
            OSError,
            http.client.HTTPException,
            subprocess.SubprocessError,
            ValueError,
        ):
            if attempt == 2:
                raise
            time.sleep(0.5)
    with (args.out / "serving-memory.jsonl").open("a") as out:
        print(json.dumps(dict(phase=phase, **point)), file=out)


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
            peak = {"rows": rows, "bytes": point}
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
