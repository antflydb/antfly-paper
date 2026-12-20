"""Export aggregate measurements only. Never emit source records, queries or responses."""

import argparse
import json
import math
from pathlib import Path

from arrival_schedule import TRAFFIC_PROTOCOL
from matched_passage_vm import FINGERPRINT, check_cap
from trial_storage import storage_metrics


def summarize_reads(rows, expected):
    if sorted(r["slot"] for r in rows) != list(range(expected)):
        raise ValueError("unaccounted or duplicate arrival")
    drops = sum(r.get("error") == "load generator at concurrency limit" for r in rows)
    served = [r for r in rows if "error" not in r]
    if any(r["arrival"] != r["slot"] / 2 for r in rows):
        raise ValueError("arrival schedule changed")
    latencies = sorted((r["completed"] - r["arrival"]) * 1000 for r in served)
    if any(t < 0 or not math.isfinite(t) for t in latencies):
        raise ValueError("invalid latency")
    return dict(
        scheduled=expected,
        completed=len(served),
        dropped=drops,
        errors=expected - drops - len(served),
        empty=sum(r["hit_count"] == 0 for r in served),
        ineligible=sum(r["ineligible"] for r in served),
        latency_ms={
            f"p{p}": latencies[math.ceil(len(latencies) * p / 100) - 1]
            if latencies
            else None
            for p in (50, 95, 99, 100)
        },
    )


def resource_metrics(window, device):
    """The interval includes baseline traffic. Cgroup memory peak is lifetime."""

    def counters(sample):
        for line in sample["io_stat"].splitlines():
            name, *fields = line.split()
            if name == device:
                return {k: int(v) for k, v in (x.split("=", 1) for x in fields)}
        raise ValueError("no I/O accounting for the capped device")

    start = counters(window["before_baseline"])
    end = counters(window["after_cutover"])
    result = {k: end[k] - start[k] for k in ("rbytes", "wbytes", "rios", "wios")}
    if min(result.values()) < 0:
        raise ValueError("device counters reset within trial")
    result["lifetime_peak_bytes_at_cutover"] = window["after_cutover"][
        "memory_peak_bytes"
    ]
    return result


def write_latency(r):
    if "write_samples_seconds" not in r:
        return None
    times = sorted(r["write_samples_seconds"])
    if (
        not times
        or len(times) != r["model_metrics"]["write_batches"]
        or not math.isclose(sum(times), r["model_metrics"]["write_call_seconds"])
        or any(t < 0 or not math.isfinite(t) for t in times)
    ):
        raise ValueError("invalid write sample series")
    return {
        f"p{p}": 1000 * times[math.ceil(p * len(times) / 100) - 1]
        for p in (50, 95, 99, 100)
    }


def summarize(root):
    def read(path):
        return json.loads(path.read_text())

    p = read(root / "protocol.json")
    if (
        p["prepared_sha256"] != FINGERPRINT
        or p["guest_cpus"] != 4
        or not 7 * 2**30 < p["guest_memory_bytes"] <= 8 * 2**30
        or p["read_iops"] != 6000
    ):
        raise ValueError("unexpected corpus or resource envelope")
    trials = []
    for i, engine in enumerate(p["order"], 1):
        folder = root / f"{i}-{engine}"
        device = read(folder / "device.json")
        check_cap(device["cap"], device["capped_device"], p["read_iops"])
        r = read(folder / "rankings" / ("pilot.json" if p["pilot"] else "result.json"))
        n = 250000 if p["pilot"] else 3901463
        if (
            r["engine"] != engine
            or bool(r.get("pilot")) != p["pilot"]
            or r["b_rows"] != n
            or r["a_rows"] != 290936
            or not r["b_indexed_counts"]
            or any(v != n for v in r["b_indexed_counts"].values())
            or r["traffic_protocol"] != TRAFFIC_PROTOCOL
            or (
                r["qps"],
                r["traffic_concurrency"],
                r["readiness_probe_ordinal"],
                r["depth"],
                r["k"],
            )
            != (2, 8, 284, 100, 20)
            or r["scheduled_arrivals"] != math.ceil(2 * r["b_ready_seconds"])
            or (
                engine == "postgres"
                and (
                    r["postgres_layout"] != p["postgres_layout"]
                    or not r["postgres_any_lexeme"]
                    or r["postgres_reader_sessions_per_tenant"] != 8
                )
            )
            or (
                engine == "antfly"
                and (
                    r["access"] != "api_key" or r["migration_write_barrier"] != "write"
                )
            )
        ):
            raise ValueError("unexpected workload or incomplete coverage")
        baseline = summarize_reads(r["baseline_traffic"], 408)
        active = summarize_reads(r["traffic"], r["scheduled_arrivals"])
        recovery = r.get("recovery", {})
        quality = r["results"]["a-after-schema-change-dense"]["quality"]
        if quality["queries"] != 408 or quality["k"] != 20:
            raise ValueError("incomplete serving quality cohort")
        recovered = recovery.get("counts", [])
        passed = (
            read(folder / "exit.json")["code"] == 0
            and recovery.get("ordered_page_matches") == [True, True]
            and len(recovered) == 2
            and all(
                counts and all(n == expected for n in counts.values())
                for counts, expected in zip(recovered, (290936, n), strict=True)
            )
            and quality["ineligible"] == 0
            and not any(
                s[k]
                for s in (baseline, active)
                for k in ("errors", "dropped", "empty", "ineligible")
            )
        )
        trials.append(
            dict(
                engine=engine,
                layout=r.get("postgres_layout"),
                image=p["images"][engine],
                storage=storage_metrics(folder),
                initial_ready_s=r["a_build_seconds"],
                b_rows=n,
                after_last_write_s=r["b_ready_seconds"]
                - r["b_writes_complete_seconds"],
                cutover_probe_s=r["cutover_seconds"],
                write_call_ms=write_latency(r),
                write_batches=r["model_metrics"]["write_batches"],
                write_call_total_s=r["model_metrics"]["write_call_seconds"],
                last_write_s=r["b_writes_complete_seconds"],
                ready_s=r["b_ready_seconds"],
                rows_per_s=n / r["b_ready_seconds"],
                a_dense_recall_at_20=quality["recall"],
                baseline_through_cutover=resource_metrics(
                    r["resource_window"], device["capped_device"]
                )
                if "resource_window" in r
                else None,
                baseline=baseline,
                active=active,
                restart_matches=recovery.get("ordered_page_matches"),
                restart_verified_s=recovery.get("verified_s"),
                serving_and_restart_passed=passed,
            )
        )
    return {"pilot": p["pilot"], "trials": trials}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(
        json.dumps(summarize(parser.parse_args().directory), indent=2, allow_nan=False)
    )
