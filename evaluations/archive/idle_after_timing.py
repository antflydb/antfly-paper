"""Run a separate maintenance trace on the timing runner's stopped volume."""

import json
import subprocess
import sys
import time
from pathlib import Path

from lifecycle import counters, difference
from matched_passage_vm import docker
from native_documents import publish
from ordinal_control import cohort, reader, validate_parent
from retained_posting_ab import snapshot, wave

KINDS = (
    "posting_checkpoint",
    "posting_rebase",
    "vector_checkpoint",
    "text_merge",
    "lsm",
    "source",
    "posting_refresh",
)
COUNTERS = (
    "start_unix_ns",
    "end_unix_ns",
    "thread_read_bytes",
    "thread_written_bytes",
    "major_faults",
)


def worker_trace(lines, trace):
    """Keep allowlisted fields only. Flag truncated or interleaved spans."""
    counts = dict(recorded=0, rejected=0)
    for line in lines:
        _, marker, payload = line.partition("maintenance_io {")
        if not marker:
            continue
        try:
            event = json.loads("{" + payload)
            if (
                event.get("kind") not in KINDS
                or not all(
                    type(event.get(k)) is int and event[k] >= 0 for k in COUNTERS
                )
                or not 0 < event["start_unix_ns"] <= event["end_unix_ns"]
            ):
                raise ValueError("invalid maintenance counters")
        except ValueError:
            counts["rejected"] += 1
            continue
        print(json.dumps({k: event[k] for k in ("kind", *COUNTERS)}), file=trace)
        counts["recorded"] += 1
    return counts


def collect(container, path):
    with (
        path.open("x") as trace,
        subprocess.Popen(
            ["docker", "logs", container],
            text=True,
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as proc,
    ):
        counts = worker_trace(proc.stdout, trace)
    if proc.returncode:
        raise RuntimeError("failed to read maintenance counters")
    return counts


def guest_second(container):
    return int(docker("exec", container, "date", "+%s"))


def bounds(start, end):
    # BusyBox supplies seconds. Round inward to avoid charging a worker
    # outside the measured interval to this phase.
    left, right = (start + 1) * 10**9, end * 10**9
    if left >= right:
        raise ValueError("invalid guest interval")
    return left, right


def quiet(container):
    before = snapshot(container)
    initial = counters(container)
    start = time.monotonic()
    time.sleep(300)
    seconds = time.monotonic() - start
    io = difference(initial, counters(container))
    after = snapshot(container)
    return dict(seconds=seconds, io=io, before=before, after=after)


def run(source, folder, corpus, workload):
    p = validate_parent(source, folder, "idle_after_timing")
    if p.get("ordinal_timing") != "shipping" or p["measurement_settings"]:
        raise ValueError("expected an unmodified shipping process")
    queries, expected, gold = cohort(folder, corpus, workload)
    result = dict(bounds={})
    settings = {"ANTFLY_BENCH_MAINTENANCE_IO": 1}
    reference = {}
    with reader(source, folder, p, settings, queries, {}) as (cid, db):
        for phase in ("first", "quiet", "after_quiet", "repeat"):
            publish(folder / "idle-progress.json", {"phase": phase})
            start = guest_second(cid)
            if phase == "quiet":
                result[phase] = quiet(cid)
            else:
                result[phase] = wave(db, cid, queries, gold, expected, reference)
            result["bounds"][phase] = bounds(start, guest_second(cid))
        # Keep only numeric maintenance events. The server log can contain
        # private application data and must never leave the host.
        result["trace"] = collect(cid, folder / "worker-io.jsonl")
    publish(folder / "idle-after-timing.json", result)
    publish(folder / "idle-progress.json", {"phase": "complete"})


if __name__ == "__main__":
    run(sys.argv[1], *map(Path, sys.argv[2:]))
