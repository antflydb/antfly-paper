"""Five-engine publisher-text lifecycle measurements. Keep raw samples private."""

import json
import math
import os
import resource
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from arrival_schedule import arrival_window
from engines import Lance
from matched_passage_report import summarize_reads
from native_documents import publish
from passage_recovery import docker, restart


def process_io():
    if sys.platform == "darwin":
        import ctypes

        # Darwin rusage_info_v2 ends in two uint64 disk byte counters.
        buf = (ctypes.c_uint64 * 20)()
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(
            os.getpid(), 2, ctypes.byref(buf)
        ):
            raise OSError("process disk accounting unavailable")
        return buf[-2], buf[-1]
    values = dict(
        line.split(": ") for line in Path("/proc/self/io").read_text().splitlines()
    )
    return int(values["read_bytes"]), int(values["write_bytes"])


def counters(container):
    if not container:
        r, w = process_io()
        stats = resource.getrusage(resource.RUSAGE_SELF)
        return dict(
            read_bytes=r,
            write_bytes=w,
            cpu_s=stats.ru_utime + stats.ru_stime,
            peak_bytes=stats.ru_maxrss * (1 if sys.platform == "darwin" else 1024),
        )

    def stat(file):
        return docker("exec", container, "cat", "/sys/fs/cgroup/" + file)

    cpu = dict(line.split() for line in stat("cpu.stat").splitlines())
    totals = dict(rbytes=0, wbytes=0, rios=0, wios=0)
    for line in stat("io.stat").splitlines():
        fields = dict(field.split("=") for field in line.split()[1:])
        for key in totals:
            totals[key] += int(fields.get(key, 0))
    return dict(
        read_bytes=totals["rbytes"],
        write_bytes=totals["wbytes"],
        read_ops=totals["rios"],
        write_ops=totals["wios"],
        cpu_s=int(cpu["usage_usec"]) / 1e6,
        peak_bytes=int(stat("memory.peak")),
    )


def difference(before, after):
    delta = {
        key: value - before[key] for key, value in after.items() if key != "peak_bytes"
    }
    if any(value < 0 for value in delta.values()):
        raise ValueError("resource counter reset")
    return dict(**delta, lifetime_peak_bytes=after["peak_bytes"])


def distribution(samples):
    values = sorted(samples)
    if not values or any(not math.isfinite(t) or t < 0 for t in values):
        raise ValueError("invalid write timings")
    return {
        f"p{p}": 1000 * values[math.ceil(p * len(values) / 100) - 1]
        for p in (50, 95, 99, 100)
    }


def evolve(db, args, queries, gold, count, populate):
    from compare import scheduled_reads, wait_for_indexed_rows

    probes = [q for q in queries if q["phase"] == "initial"]
    if not probes:
        raise ValueError("missing pre-evolution searches")
    with arrival_window() as window, ThreadPoolExecutor(1) as pool:
        start = time.monotonic()
        future = pool.submit(
            scheduled_reads,
            db,
            probes,
            gold,
            args,
            "hybrid",
            start,
            window,
            compact=True,
        )
        slots = 0
        try:
            db.evolve()
            populate()
            finished = time.monotonic()
            wait_for_indexed_rows(db, count, "A")
            ready = time.monotonic()
            slots = math.ceil((ready - start) * args.qps)
        finally:
            window.close(slots)
        rows = [r for r in future.result() if r["slot"] < slots]
    publish(args.out / "concurrent.json", rows)
    return start, finished, ready, summarize_reads(rows, slots)


def probe_set(db, args, selected):
    from compare import observations

    return [
        observations(
            db, q, "a", "dense", args.depth, args.k, set(eligible), require_hits=True
        )
        for q, eligible in selected
    ]


def verify(db, args, queries, gold, count):
    selected = {}
    for q in queries:
        if q["phase"] == "after-schema-change" and q["tenant"] not in selected:
            selected[q["tenant"]] = (q, gold[q["id"]]["eligible"])
    probes = list(selected.values())
    if not probes:
        raise ValueError("missing restart probes")

    def check():
        return probe_set(db, args, probes)

    if isinstance(db, Lance):
        publish(
            args.out / "reopen.json",
            dict(
                name=db.name,
                count=count,
                selected=probes,
                before=check(),
                depth=args.depth,
                k=args.k,
            ),
        )
        return
    result = restart(
        args.lifecycle_container, [db], [count], check, label="officeqa.lifecycle"
    )
    publish(args.out / "recovery.json", result)
    if not all(result["ordered_page_matches"]):
        raise RuntimeError("restart ranking changed")


def reopen_lance(folder, endpoint):
    from types import SimpleNamespace

    data = json.loads((folder / "reopen.json").read_text())
    start = time.monotonic()
    db = Lance(endpoint, data["name"])
    db.table = db.db.open_table(db.name)
    counts = db.indexed_counts()
    if counts != {"rows": data["count"]}:
        raise ValueError("reopened row count differs")
    pages = probe_set(
        db, SimpleNamespace(depth=data["depth"], k=data["k"]), data["selected"]
    )
    matches = [x == y for x, y in zip(pages, data["before"], strict=True)]
    publish(
        folder / "recovery.json",
        dict(
            verified_s=time.monotonic() - start,
            counts=[counts],
            ordered_page_matches=matches,
        ),
    )
    if not all(matches):
        raise RuntimeError("reopened ranking changed")


if __name__ == "__main__":
    reopen_lance(Path(sys.argv[1]), sys.argv[2])


def audit_lifecycle(folder, run, storage):
    """Recompute summary metrics without exporting any private observations."""

    def read(name):
        return json.loads((folder / name).read_text())

    data = run["lifecycle"]
    n = run["rows"]
    writes = read("insert-seconds.json")
    if (
        len(writes) != math.ceil(n / data["initial_batch_size"])
        or len(writes) != data["initial_batches"]
        or distribution(writes) != data["initial_write_ms"]
    ):
        raise ValueError("write receipt mismatch")
    reads = read("concurrent.json")
    times = run["load_seconds"]
    duration = times["schema_change_and_population"] + times["indexed_count_wait"]
    active = summarize_reads(reads, math.ceil(duration * 2))
    if active != data["concurrent"]:
        raise ValueError("concurrent read receipt mismatch")
    recovery = read("recovery.json")
    if (
        not recovery["ordered_page_matches"]
        or len(recovery["counts"]) != 1
        or not recovery["counts"][0]
        or any(v != n for v in recovery["counts"][0].values())
    ):
        raise ValueError("incomplete recovery verification")
    if not storage:
        raise ValueError("missing storage receipt")
    final = storage["after_restart_bytes"]
    resources = {}
    for stage in ("initial_resources", "evolution_resources", "query_resources"):
        row = data[stage]
        if any(
            type(v) not in (int, float) or not math.isfinite(v) or v < 0
            for v in row.values()
        ):
            raise ValueError("invalid resource measurement")
        resources[stage] = {
            k: row[k]
            for k in (
                "read_bytes",
                "write_bytes",
                "cpu_s",
                "lifetime_peak_bytes",
                "read_ops",
                "write_ops",
            )
            if k in row
        }
    inspected = active["completed"]
    active["completed_per_s"] = inspected / max(
        [duration] + [r["completed"] for r in reads if "error" not in r]
    )
    active["citation_hit_rate"] = (
        sum(r["cited_page_returned"] for r in reads if "error" not in r) / inspected
        if inspected
        else None
    )
    verified = all(v is True for v in recovery["ordered_page_matches"])
    return dict(
        measurement_scope="embedded process"
        if run["engine"] == "lance"
        else "server cgroup",
        initial_rows_per_s=n / times["initial_create_load_finish"],
        initial_batch_size=data["initial_batch_size"],
        initial_batches=len(writes),
        initial_write_ms=distribution(writes),
        initial_logical_bytes=data["initial_logical_bytes"],
        initial_write_amplification=resources["initial_resources"]["write_bytes"]
        / data["initial_logical_bytes"],
        after_restart_bytes_per_row=final / n if final is not None else None,
        concurrent=active,
        recovery=dict(
            ordered_matches=verified,
            probes=len(recovery["ordered_page_matches"]),
            **{
                key: recovery.get(key)
                for key in ("verified_s", "shutdown_s", "service_ready_s", "exit_code")
            },
        ),
        passed=verified
        and all(
            active[key] == 0 for key in ("errors", "dropped", "ineligible", "empty")
        )
        and all(cell["quality"]["ineligible"] == 0 for cell in run["results"].values()),
        **resources,
    )
