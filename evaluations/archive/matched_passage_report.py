"""Export aggregate measurements only. Never emit source records, queries or responses."""

import argparse
import hashlib
import json
import math
import random
from itertools import pairwise
from pathlib import Path

from arrival_schedule import TRAFFIC_PROTOCOL
from matched_passage_vm import FINGERPRINT, check_cap
from postcutover_effort import percentile, question_key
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


def scored_replacement(results, rankings=None):
    """Keep the first filtered pass separate from warm effort diagnostics."""
    out = {}
    for mode in ("lexical", "dense", "hybrid"):
        row = results["b-after-schema-change-" + mode]
        q = row["quality"]
        if (
            row["queries"] != 408
            or q["queries"] != 408
            or q["k"] != 20
            or not 0 <= q["recall"] <= 1
            or not 0 < row["p95_seconds"] < math.inf
            or type(q["ineligible"]) is not int
            or q["ineligible"] < 0
        ):
            raise ValueError("invalid replacement cohort or measurements")
        out[mode] = dict(
            queries=408,
            p95_ms=1000 * row["p95_seconds"],
            recall_at_20=q["recall"],
            ineligible=q["ineligible"],
        )
        if rankings is not None:
            path = rankings / f"b-after-schema-change-{mode}-seconds.json"
            if path.exists():
                times = sorted(json.loads(path.read_text()))
                if (
                    len(times) != row["queries"]
                    or any(not 0 < t < math.inf for t in times)
                    or times[math.ceil(len(times) * 0.95) - 1] != row["p95_seconds"]
                ):
                    raise ValueError("invalid first-pass timing series")
                out[mode].update(
                    {
                        f"p{p}_ms": 1000 * times[math.ceil(len(times) * p / 100) - 1]
                        for p in (50, 99, 100)
                    }
                )
    return out


def dense_repeats(rankings):
    """Check all three recovered passes against the same run's first page lists."""
    effort = rankings / "effort"
    if not (effort / "repeats.json").exists():
        return None
    first = json.loads((rankings / "b-after-schema-change-dense.json").read_text())
    reference = list(first.values())  # compare.replay writes in frozen query order.
    summaries = json.loads((effort / "repeats.json").read_text())
    if len(reference) != 408 or len(summaries) != 3:
        raise ValueError("incomplete dense comparison")
    passes = []
    for number, summary in enumerate(summaries, 1):
        path = effort / f"repeat-{number}.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        if len(rows) != 408 or any(
            r["index"] != i or r["effort"] != 50 or not 0 < r["ms"] < math.inf
            for i, r in enumerate(rows)
        ):
            raise ValueError("invalid repeat schedule")
        matches = sum(
            r["pages"] == pages for r, pages in zip(rows, reference, strict=True)
        )
        times = sorted(r["ms"] for r in rows)
        p95 = times[math.ceil(len(times) * 0.95) - 1]
        if (
            summary["pass_number"] != number
            or summary["ordered_page_matches"] != matches
            or summary["all_queries"]["p95_ms"] != p95
        ):
            raise ValueError("repeat measurements disagree with journal")
        passes.append(
            dict(pass_number=number, ordered_page_matches=matches, p95_ms=p95)
        )
    return passes


def paired_dense(control, candidate, query_file):
    """Resample whole questions, preserving their paired variants and weights."""
    raw = query_file.read_bytes()
    queries = [q for q in json.loads(raw) if q["phase"] == "after-schema-change"]
    ids = [q["id"] for q in queries]
    groups = {}
    for i, q in enumerate(queries):
        groups.setdefault(question_key(q), []).append(i)
    if len(groups) != 90 or len(ids) != 408 or len(set(ids)) != 408:
        raise ValueError("unexpected paired cohort")

    control_protocol = json.loads((control / "protocol.json").read_text())

    def series(root):
        p = json.loads((root / "protocol.json").read_text())
        if (
            p["order"] != ["antfly"]
            or p["pilot"]
            or p["read_iops"] not in (300, 6000)
            or p["read_iops"] != control_protocol["read_iops"]
            or p["prepared_sha256"] != FINGERPRINT
            or p["queries_sha256"] != hashlib.sha256(raw).hexdigest()
        ):
            raise ValueError("mismatched input for dense comparison")
        folder = root / "1-antfly" / "rankings"
        label = "b-after-schema-change-dense"
        order = json.loads((folder / f"{label}.json").read_text())
        times = json.loads((folder / f"{label}-seconds.json").read_text())
        row = json.loads((folder / "result.json").read_text())["results"][label]
        q = row["quality"]
        if (
            list(order) != ids
            or len(times) != len(ids)
            or any(not 0 < t < math.inf for t in times)
            or percentile(times, 0.95) != row["p95_seconds"]
            or q["k"] != 20
            or q["per_query"].keys() != order.keys()
        ):
            raise ValueError("dense pass differs from frozen query schedule")
        scores = [q["per_query"][k]["recall"] for k in ids]
        if any(not 0 <= v <= 1 for v in scores) or not math.isclose(
            sum(scores) / len(scores), q["recall"]
        ):
            raise ValueError("inconsistent dense recall")
        return times, scores, order

    old_t, old_q, old_pages = series(control)
    new_t, new_q, new_pages = series(candidate)
    rng = random.Random(20261222)
    clusters = list(groups.values())
    recall, latency = [], []
    for _ in range(5000):
        idx = [i for g in rng.choices(clusters, k=len(clusters)) for i in g]
        recall.append(100 * sum(new_q[i] - old_q[i] for i in idx) / len(idx))
        latency.append(
            100
            * (
                percentile([new_t[i] for i in idx], 0.95)
                / percentile([old_t[i] for i in idx], 0.95)
                - 1
            )
        )
    return dict(
        ordered_page_matches=sum(old_pages[q] == new_pages[q] for q in ids),
        recall_change_pp=100 * (sum(new_q) - sum(old_q)) / len(ids),
        recall_change_pp_ci=[percentile(recall, p) for p in (0.025, 0.975)],
        p95_change_pct=100 * (percentile(new_t, 0.95) / percentile(old_t, 0.95) - 1),
        p95_change_pct_ci=[percentile(latency, p) for p in (0.025, 0.975)],
    )


def matched_memory_timing(control, candidate, query_file):
    """Keep release measurements separate from allocator and warmup probes."""
    from matched_passage_vm import SCRATCH_SWITCHES, dense_candidate_settings

    def load(root):
        p = json.loads((root / "protocol.json").read_text())
        if (
            not p.get("candidate_timing")
            or p.get("first_dense_profile")
            or p.get("retained_memory_screen")
            or p["pilot"]
            or p["order"] != ["antfly"]
        ):
            raise ValueError("require two uninstrumented full Antfly runs")
        return p

    before, after = load(control), load(candidate)
    for key in (
        "antfly_b_layout",
        "read_iops",
        "device",
        "prepared_sha256",
        "guest_cpus",
        "guest_memory_bytes",
        "guest_kernel",
        "corpus_manifest_sha256",
        "queries_sha256",
        "probe",
        "qps",
        "max_inflight",
    ):
        if before[key] != after[key]:
            raise ValueError("unmatched workloads or hardware")
    base = {
        k: v
        for k, v in dense_candidate_settings().items()
        if not k.startswith("ANTFLY_BENCH_")
    }
    switches = {"ANTFLY_EXPERIMENT_" + k.upper() for k in SCRATCH_SWITCHES}
    flags = after["measurement_settings"]
    changed = set(flags) - base.keys()
    is_base = before.get("base_timing", False)
    if (
        after.get("base_timing")
        or before["measurement_settings"] != ({} if is_base else base)
        or (not is_base and not changed)
        or not changed <= switches
        or flags != base | dict.fromkeys(changed, 1)
    ):
        raise ValueError("unexpected timing treatment")

    old, new = [summarize(directory)["trials"][0] for directory in (control, candidate)]
    pair = paired_dense(control, candidate, query_file)
    return dict(
        controls=sorted(flags if is_base else changed),
        **({"base_timing": True} if is_base else {}),
        paired_first_dense=pair,
        **memory_outcome(old, new, pair),
    )


def memory_outcome(old, new, pair):
    """One matched pair can screen performance, without establishing stability."""

    def rate(row, key):
        seconds = row[key]
        if not 0 < seconds <= row["ready_s"] < math.inf:
            raise ValueError("invalid convergence interval")
        return row["b_rows"] / seconds

    def change(key):
        return 100 * (rate(new, key) / rate(old, key) - 1)

    ack = change("last_write_s")
    ready = change("ready_s")
    dense = new["first_replacement_pass"]["dense"]
    return dict(
        acknowledged_rows_per_s_change_pct=ack,
        searchable_rows_per_s_change_pct=ready,
        checks=dict(
            control_correct=old["serving_and_restart_passed"],
            candidate_correct=new["serving_and_restart_passed"],
            dense_p95_below_795_ms=dense["p95_ms"] < 795,
            dense_recall_at_least_26_pct=dense["recall_at_20"] >= 0.26,
            ordered_dense_pages_identical=pair["ordered_page_matches"] == 408,
            ingestion_within_budget=min(ack, ready) > -5,
        ),
    )


def phase_io(path):
    """Compare adjacent cgroup samples without crossing the restart."""
    from serving_memory import PHASES

    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if [r["phase"] for r in rows] != list(PHASES):
        raise ValueError("missing or reordered phase samples")
    gauges = ("RssAnon", "VmRSS", "anon", "file", "peak_bytes")
    counts = (
        "read_ops",
        "write_ops",
        "read_bytes",
        "write_bytes",
        "pgmajfault",
        "workingset_refault_file",
    )
    out = {}
    prev = None
    for row in rows:
        if any(
            type(row[k]) is not int or row[k] < 0
            for k in (*counts, *gauges, "start_ns", "end_ns")
        ):
            raise ValueError("invalid phase counters")
        if row["end_ns"] < row["start_ns"] or (
            prev and prev["end_ns"] > row["start_ns"]
        ):
            raise ValueError("invalid phase ordering")
        phase = row["phase"]
        item = {k: row[k] for k in gauges}
        if prev and phase != "recovered":
            item["delta"] = {k: row[k] - prev[k] for k in counts}
            if min(item["delta"].values()) < 0:
                raise ValueError("phase counter reset")
            item["elapsed_s"] = (row["start_ns"] - prev["end_ns"]) / 1e9
        out[phase] = item
        prev = row
    return out


def dense_residency(samples, lexical_end, dense_end):
    """Summarize only samples wholly inside the first timed dense pass.

    Sampling runs every 20 seconds, with time recorded in whole seconds.
    File residency and anonymous bytes are gauges. Faults and refaults are
    cumulative for one cgroup. Deltas cover only the sampled interval.
    """
    rows = [r for r in samples if lexical_end < r["t"] and r["t"] + 1 <= dense_end]
    if (
        len(rows) < 2
        or rows[0]["t"] - lexical_end > 42
        or dense_end - rows[-1]["t"] > 42
        or any(not 0 < b["t"] - a["t"] <= 42 for a, b in pairwise(rows))
    ):
        raise ValueError("incomplete dense memory series")
    out = dict(samples=len(rows), sampled_s=rows[-1]["t"] - rows[0]["t"])
    for key in ("anon", "file", "pgmajfault", "workingset_refault_file"):
        values = [r[key] for r in rows]
        if any(type(v) is not int or v < 0 for v in values):
            raise ValueError("invalid cgroup sample")
        if key in ("anon", "file"):
            out[key + "_bytes"] = dict(
                first=values[0], last=values[-1], peak=max(values)
            )
        else:
            if any(a > b for a, b in pairwise(values)):
                raise ValueError("cgroup counters reset during dense pass")
            out[key] = values[-1] - values[0]
    return out


def summarize(root, resident=None):
    def read(path):
        return json.loads(path.read_text())

    p = read(root / "protocol.json")
    if (
        p["prepared_sha256"] != FINGERPRINT
        or p["guest_cpus"] != 4
        or not 7 * 2**30 < p["guest_memory_bytes"] <= 8 * 2**30
        or p["read_iops"] not in (300, 6000)
    ):
        raise ValueError("unexpected corpus or resource envelope")
    if resident is not None and (p["pilot"] or p["order"] != ["antfly"]):
        raise ValueError("memory series requires a single full Antfly trial")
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
        layout = r.get("postgres_layout")
        if engine == "antfly":
            layout = r.get("antfly_b_layout", "shared")
            if layout not in ("shared", "tenant-tables") or layout != p.get(
                "antfly_b_layout", "shared"
            ):
                raise ValueError("unexpected Antfly replacement layout")
        rankings = folder / "rankings"
        replacement = {} if p["pilot"] else scored_replacement(r["results"], rankings)
        repeats = (
            dense_repeats(rankings) if engine == "antfly" and not p["pilot"] else None
        )
        memory = None
        if resident is not None:
            # Use the original private run directory. A copied file's mtime
            # may no longer identify the boundary between serial passes.
            ranks = folder / "rankings"
            memory = dense_residency(
                (json.loads(line) for line in resident.read_text().splitlines()),
                (ranks / "b-after-schema-change-lexical.json").stat().st_mtime,
                (ranks / "b-after-schema-change-dense.json").stat().st_mtime,
            )
        recovered = recovery.get("counts", [])
        passed = (
            read(folder / "exit.json")["code"] == 0
            and recovery.get("ordered_page_matches") == [True, True]
            and recovery.get("exit_code") == 0
            and all(row["ordered_page_matches"] == 408 for row in repeats or [])
            and len(recovered) == 2
            and all(
                counts and all(n == expected for n in counts.values())
                for counts, expected in zip(recovered, (290936, n), strict=True)
            )
            and quality["ineligible"] == 0
            and not any(v["ineligible"] for v in replacement.values())
            and not any(
                s[k]
                for s in (baseline, active)
                for k in ("errors", "dropped", "empty", "ineligible")
            )
        )
        serving = {}
        if p.get("serving_memory"):
            from serving_memory import ingest_report, report, separate_activity

            if engine != "antfly" or p["pilot"] or not repeats:
                raise ValueError("expected complete matched memory trial")
            serving["serving_memory_bytes"] = report(rankings)
            if p.get("first_dense_profile"):
                from first_dense import summarize as summarize_first_dense

                serving["first_dense_diagnostic"] = summarize_first_dense(rankings)
            if p.get("fixed_memory_passes"):
                from serving_memory import fixed_report, fixed_work

                serving["fixed_memory_bytes"] = fixed_report(
                    rankings,
                    p["fixed_memory_passes"],
                    p["measurement_settings"].get("ANTFLY_BENCH_OWNER_ALLOCATIONS")
                    == 1,
                )
                serving["fixed_work"] = fixed_work(rankings, p["fixed_memory_passes"])
            separate_activity(serving, p["measurement_settings"])
            serving["replacement_memory"] = ingest_report(
                folder / "ingest-memory.jsonl", n
            )
        if p.get("retained_memory_screen"):
            from retained_memory_screen import summarize_screen

            if not p.get("serving_memory") or engine != "antfly":
                raise ValueError("expected a matched reader screen")
            serving["reader_screen"] = summarize_screen(folder / "screen")
        if p.get("base_timing") and (
            not p.get("candidate_timing")
            or p["measurement_settings"]
            or p.get("verify_ordinal_control")
            or p.get("first_dense_profile")
        ):
            raise ValueError("invalid base receipt")
        if p.get("candidate_timing") and (
            not repeats
            or p.get("serving_memory")
            or p.get("fixed_memory_passes")
            or p["measurement_settings"] != read(folder / "applied.json")
            or any(k.startswith("ANTFLY_BENCH_") for k in p["measurement_settings"])
        ):
            raise ValueError("invalid uninstrumented receipt")
        if "ordinal_timing" in p:
            from matched_passage_vm import ordinal_settings

            if (
                not p.get("candidate_timing")
                or p.get("base_timing")
                or p.get("verify_ordinal_control")
                or engine != "antfly"
                or p["measurement_settings"] != ordinal_settings(p["ordinal_timing"])
            ):
                raise ValueError("invalid ordinal timing arm")
            serving["ordinal_timing"] = p["ordinal_timing"]
            serving["phase_io"] = phase_io(rankings / "phase-io.jsonl")
        if p.get("verify_ordinal_control"):
            from ordinal_control import control_receipt

            if not p.get("candidate_timing") or engine != "antfly":
                raise ValueError("unexpected ordinal control")
            serving["ordinal_control"] = control_receipt(
                p["measurement_settings"], read(folder / "ordinal-control.json")
            )
        trials.append(
            dict(
                **serving,
                engine=engine,
                layout=layout,
                first_replacement_pass=replacement or None,
                default_dense_repeats=repeats,
                first_dense_residency=memory,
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
                shutdown_s=recovery.get("shutdown_s"),
                service_ready_s=recovery.get("service_ready_s"),
                restart_verified_s=recovery.get("verified_s"),
                serving_and_restart_passed=passed,
            )
        )
    return {
        "pilot": p["pilot"],
        "read_iops": p["read_iops"],
        "candidate_timing": bool(p.get("candidate_timing")),
        "trials": trials,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    compare = parser.add_mutually_exclusive_group()
    compare.add_argument("--compare-dense", type=Path, metavar="CONTROL")
    compare.add_argument("--compare-memory-timing", type=Path, metavar="CONTROL")
    parser.add_argument(
        "--queries", type=Path, help="Frozen queries for paired comparison"
    )
    parser.add_argument(
        "--resident",
        type=Path,
        help="private 20-second cgroup samples from the same Antfly run",
    )
    args = parser.parse_args()
    if bool(args.compare_dense or args.compare_memory_timing) != bool(args.queries):
        parser.error("supply --queries with either comparison")
    report = summarize(args.directory, args.resident)
    if args.compare_memory_timing:
        report["memory_timing"] = matched_memory_timing(
            args.compare_memory_timing, args.directory, args.queries
        )
    if args.compare_dense:
        summarize(args.compare_dense)
        report["paired_first_dense"] = paired_dense(
            args.compare_dense, args.directory, args.queries
        )
    print(json.dumps(report, indent=2, allow_nan=False))
