"""Offline, private-host reader comparison for a stopped disposable Antfly volume.

Start with an archived, verified database and a disposable working volume.
Supply normal benchmark authentication through ARCHIVE_ANTFLY_AUTH. Do not
pass credentials on the command line or store them in reports.
"""

import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.request import urlopen

from engines import Antfly, call
from lifecycle import counters, difference
from native_documents import publish
from postcutover_effort import percentile

_FORWARD = ((False, False), (True, False), (True, True), (False, True))
ARMS = _FORWARD + _FORWARD[::-1]
ORDINAL_ARMS = (False, True, True, False)
# Finish on windows so the optional effort diagnostic runs after all timings.
WINDOW_ARMS = (True, False, False, True)


def summarize(out):
    """Reject partial or unmatched comparisons and report each run separately."""
    if json.loads((out / "phase.json").read_text()) != dict(
        phase="complete", arms=len(ARMS)
    ):
        raise ValueError("incomplete comparison")
    receipt = []
    counts = set()
    for i, (refill, sample) in enumerate(ARMS):
        d = json.loads((out / f"{i}.json").read_text())
        if (d["arm"], d["refill"], d["sample"]) != (i, refill, sample):
            raise ValueError("configuration mismatch")
        pressure = d["pressure"]
        if not 0 < pressure["after"] < pressure["before"] or pressure["requested"] <= 0:
            raise ValueError("no measured reclaim")
        phases = {}
        for name in ("first", "repeat", "after_reclaim"):
            row = d[name]
            counts.add(row["count"])
            if not 0 < row["p50_ms"] <= row["p95_ms"] <= row[
                "max_ms"
            ] or not math.isfinite(row["max_ms"]):
                raise ValueError("invalid latency")
            phases[name] = dict(
                p95_ms=row["p95_ms"],
                reads=row["io"]["read_ops"],
                read_bytes=row["io"]["read_bytes"],
            )
        receipt.append(
            dict(
                arm=i,
                refill=refill,
                sample=sample,
                phases=phases,
                reclaimed_bytes=pressure["before"] - pressure["after"],
            )
        )
    if len(counts) != 1 or not 0 < next(iter(counts)) <= 408:
        raise ValueError("unmatched schedules")
    return dict(queries_per_pass=counts.pop(), runs=receipt)


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], stderr=subprocess.PIPE, text=True
    ).strip()


def snapshot(container):
    mem = dict(
        line.split()
        for line in docker(
            "exec", container, "cat", "/sys/fs/cgroup/memory.stat"
        ).splitlines()
    )
    return {
        k: int(mem[k])
        for k in ("anon", "file", "pgmajfault", "workingset_refault_file")
    }


def flags(refill, sample, ordinal=None, windows=None):
    if windows is not None:
        if not ordinal or not refill or sample:
            raise ValueError("window comparison requires default ordinal ranges")
        return ["-e", f"ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_WINDOWS={int(windows)}"]
    # Sampling alone is the negative control. The reader gates sampling on refill.
    args = [
        "-e",
        f"ANTFLY_EXPERIMENT_REFILL_EVICTED_POSTINGS={int(refill)}",
        "-e",
        f"ANTFLY_EXPERIMENT_SAMPLE_POSTING_RESIDENCY={int(sample)}",
    ]

    if ordinal is not None:
        args.extend(
            [
                "-e",
                "ANTFLY_EXPERIMENT_POST_INGEST_RECLAIM=1",
                "-e",
                f"ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_RANGES={int(ordinal)}",
            ]
        )
    return args


def check_response(q, hits, gold, expected):
    eligible = set(gold[q["id"]]["eligible"])
    if not 0 < len(hits) <= 100 or any(
        p.rsplit("#page=", 1)[0] not in eligible for _, p in hits
    ):
        raise ValueError("empty or ineligible dense response")
    if len(set(i for i, _ in hits)) != len(hits):
        raise ValueError("duplicate candidate ID")
    pages = list(dict.fromkeys(p for _, p in hits))[:20]
    if pages != expected[q["id"]]:
        raise ValueError("unexpected ordered pages")


def open_subject(container, readers, queries):
    endpoint = "http://" + docker("port", container, "8080/tcp").splitlines()[0]
    if not endpoint.startswith("http://127.0.0.1:"):
        raise ValueError("expected loopback")
    deadline = time.monotonic() + 180
    while True:
        try:
            tables = call(
                endpoint + "/db/v1/tables",
                "GET",
                auth=os.environ["ARCHIVE_ANTFLY_AUTH"],
            )
            (b,) = [
                t for t in tables if re.fullmatch("archive[a-f0-9]{10}b", t["name"])
            ]
            db = Antfly(endpoint, b["name"], "write", access="api_key")
            db.text_index = db.full_text_index(b)
            if set(db.indexed_counts().values()) == {3901463}:
                break
        except (ValueError, RuntimeError, OSError):
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError("initial coverage")
        time.sleep(0.5)
    for tenant in sorted({q["tenant"] for q in queries}):
        if tenant not in ("archive", "public", "audit"):
            raise ValueError("unknown tenant")
        if tenant not in readers:
            # Existing users and row filters from the original benchmark.
            key = call(
                endpoint + "/auth/v1/users/" + db.name + tenant + "/api-keys",
                "POST",
                {"name": "posting-ab-" + os.urandom(6).hex()},
                db.admin,
            )
            from engines import ApiKey

            readers[tenant] = ApiKey(key["key_id"], key["key_secret"])
    db.readers = readers
    return db


def wave(db, container, queries, gold, expected, reference, *, samples=None):
    start = snapshot(container)
    before = counters(container)
    durations = []
    for q in queries:
        clock = time.monotonic()
        hits = db.search(q, q["b"], "dense", 100)
        durations.append((time.monotonic() - clock) * 1000)
        check_response(q, hits, gold, expected)
        if reference.setdefault(q["id"], hits) != hits:
            raise ValueError("ordered candidate mismatch")
    delta = difference(before, counters(container))
    if samples is not None:
        publish(samples, durations)
    return dict(
        count=len(durations),
        p50_ms=percentile(durations, 0.50),
        p95_ms=percentile(durations, 0.95),
        p99_ms=percentile(durations, 0.99),
        max_ms=max(durations),
        seconds=sum(durations) / 1000,
        io=delta,
        before=start,
        after=snapshot(container),
    )


def stats(port):
    if not re.fullmatch("127[.]0[.]0[.]1:[0-9]+", port):
        raise ValueError("metrics port")
    with urlopen("http://" + port + "/metrics", timeout=10) as response:
        raw = response.read(8388608).decode()
    kept = {}
    for line in raw.splitlines():
        m = re.fullmatch(
            r'(antfly_(?:resource|lsm_cache|hbc_cache|dense_cache|full_text|text_merge)\w*bytes)(?:\{(?:kind|slice)="([a-z._]+)"\})? ([0-9]+)',
            line,
        )
        if m:
            kept[m[1] + "." + (m[2] or "")] = int(m[3])
    return kept


def ordinal_profiles(db, queries, gold, expected, reference):
    """Probe the same 24 positions outside the timed passes."""
    snapshots = 0
    reported = lookups = cache_hits = 0
    ms = []
    for q in queries[::17]:
        response = db.query(q, q["b"], "dense", 100, profile=True)
        hits = [(h["_id"], h["_source"]["page"]) for h in response["hits"]["hits"]]
        check_response(q, hits, gold, expected)
        if hits != reference[q["id"]]:
            raise ValueError("profile changed candidate order")
        profile = response.get("profile", {}).get("dense_search", {})
        snapshots += profile.get("search_route") in (
            "hbc_snapshot",
            "hbc_snapshot_native",
        )
        total, hits = profile.get("ordinal_lookups"), profile.get("ordinal_cache_hits")
        if total is not None or hits is not None:
            if (
                type(total) is not int
                or type(hits) is not int
                or not 0 <= hits <= total
            ):
                raise ValueError("invalid ordinal counters")
            reported += 1
            lookups += total
            cache_hits += hits
        ns = profile.get("constraint_ordinals_ns")
        if type(ns) is int and ns >= 0:
            ms.append(ns / 1e6)
    return dict(
        probes=len(queries[::17]),
        counter_probes=reported,
        ordinal_lookups=lookups,
        ordinal_cache_hits=cache_hits,
        snapshot_routes=snapshots,
        reported=len(ms),
        ordinal_p95_ms=percentile(ms, 0.95) if ms else None,
    )


def summarize_ordinals(out, *, windows=False):
    """Fail closed on incomplete runs, reordered arms or mismatched settings."""

    def read(name):
        return json.loads((out / name).read_text())

    if read("phase.json") != dict(phase="complete", arms=len(ORDINAL_ARMS)):
        raise ValueError("incomplete ordinal comparison")
    runs = []
    for i, enabled in enumerate(WINDOW_ARMS if windows else ORDINAL_ARMS):
        result = read(f"{i}.json")
        if (
            result["arm"] != i
            or result["ordinal"] is not (True if windows else enabled)
            or result.get("windows") is not (enabled if windows else None)
            or result["refill"] is not True
            or result["sample"] is not False
        ):
            raise ValueError("ordinal configuration mismatch")
        phases = {}
        for name in ("first", "repeat"):
            row = result[name]
            times = read(f"{i}-{name}-ms.json")
            if (
                row["count"] != 408
                or len(times) != 408
                or not all(0 < t < math.inf for t in times)
                or any(
                    percentile(times, k / 100) != row[f"p{k}_ms"] for k in (50, 95, 99)
                )
                or max(times) != row["max_ms"]
            ):
                raise ValueError("incomplete ordinal pass")
            phases[name] = dict(
                p50_ms=row["p50_ms"],
                p95_ms=row["p95_ms"],
                p99_ms=row["p99_ms"],
                max_ms=row["max_ms"],
                reads=row["io"]["read_ops"],
                read_bytes=row["io"]["read_bytes"],
            )
        diag = result["diagnostic"]
        if diag["probes"] != 24 or not (
            0 <= diag["snapshot_routes"] <= 24 and 0 <= diag["reported"] <= 24
        ):
            raise ValueError("incomplete profile probes")
        window_stats = {}
        if windows:
            total, hits = diag["ordinal_lookups"], diag["ordinal_cache_hits"]
            if (
                diag["counter_probes"] != 24
                or type(total) is not int
                or type(hits) is not int
                or not 0 <= hits <= total
                or total == 0
            ):
                raise ValueError("missing or inconsistent ordinal counters")
            window_stats = dict(
                windows=enabled, ordinal_lookups=total, ordinal_cache_hits=hits
            )
        runs.append(
            dict(
                arm=i,
                ordinal=result["ordinal"],
                **window_stats,
                phases=phases,
                diagnostic={
                    key: diag[key]
                    for key in (
                        "probes",
                        "snapshot_routes",
                        "reported",
                        "ordinal_p95_ms",
                    )
                },
            )
        )
    return dict(queries_per_pass=408, runs=runs)


def compare(
    corpus,
    workload,
    rankings,
    volume,
    image,
    device,
    rate,
    out,
    prepare,
    limit=48,
    *,
    pressure=None,
    ordinal_ab=False,
    window_ab=False,
    check_effort=False,
):
    if check_effort and not window_ab:
        raise ValueError("effort check requires the final windows arm")
    if window_ab:
        if ordinal_ab:
            raise ValueError("choose one comparison")
        ordinal_ab = True
    if ordinal_ab and (limit != 408 or pressure is not None):
        raise ValueError(
            "ordinal comparison requires both full passes without artificial pressure"
        )
    if not re.fullmatch("[a-f0-9]{64}", volume) or not re.fullmatch(
        "sha256:[a-f0-9]{64}", image
    ):
        raise ValueError("expected pinned image and volume IDs")
    if (
        not re.fullmatch(r"/dev/[a-z0-9]+", device)
        or not isinstance(rate, int)
        or rate <= 0
    ):
        raise ValueError("invalid device or read limit")
    if not 1 <= limit <= 408:
        raise ValueError("invalid sample size")

    def read(p):
        return json.loads(Path(p).read_text())

    expected = read(rankings / "b-after-schema-change-dense.json")
    gold = read(workload / "judgments.json")
    all_queries = [
        q for q in read(corpus / "queries.json") if q["phase"] == "after-schema-change"
    ]
    if (
        len(set(expected)) != 408
        or len(all_queries) != 408
        or list(expected) != [q["id"] for q in all_queries]
    ):
        raise ValueError("query order")
    indices = [math.floor(i * 408 / limit) for i in range(limit)]
    queries = [all_queries[i] for i in indices]
    readers, reference = {}, {}
    out.mkdir()
    arms = (
        [(True, False, True if window_ab else flag) for flag in ORDINAL_ARMS]
        if ordinal_ab
        else [(a, b, None) for a, b in ARMS]
    )
    for ix, (refill, sample, ordinal) in enumerate(arms):
        if docker("ps", "-q"):
            raise ValueError("guest busy")
        preparation = prepare(volume)
        windows = WINDOW_ARMS[ix] if window_ab else None
        args = [
            "run",
            "-d",
            "--label",
            "officeqa.refill=1",
            "--device-read-iops",
            f"{device}:{rate}",
            "--ulimit",
            "nofile=65536:65536",
            "-p",
            "127.0.0.1::8080",
            "-p",
            "127.0.0.1::4200",
            "--mount",
            "type=volume,src=" + volume + ",dst=/antflydb",
            "-e",
            "ANTFLY_EXPERIMENT_HOT_POSTING_MIB=256",
            "-e",
            "ANTFLY_EXPERIMENT_DENSE_REPLAY_SUBTREES=1",
            *flags(refill, sample, ordinal, windows),
            image,
            "standalone",
            "--host",
            "0.0.0.0",
            "--port",
            "8080",
            "--auth",
            "true",
            "--health",
            "true",
            "--health-port",
            "4200",
            "--data-dir",
            "/antflydb",
        ]
        publish(out / "phase.json", dict(arm=ix, phase="startup"))
        t = time.monotonic()
        cid = docker(*args)
        try:
            if docker("inspect", "-f", "{{.Image}}", cid) != image:
                raise RuntimeError("image changed")
            cap = docker("exec", cid, "cat", "/sys/fs/cgroup/io.max")
            if not any(f"riops={rate}" in line.split() for line in cap.splitlines()):
                raise ValueError("unverified read cap")
            db = open_subject(cid, readers, queries)
            first = db.search(queries[-1], queries[-1]["b"], "dense", 100)
            check_response(queries[-1], first, gold, expected)
            result = dict(
                arm=ix, refill=refill, sample=sample, startup=time.monotonic() - t
            )
            if ordinal_ab:
                result["ordinal"] = ordinal
                if window_ab:
                    result["windows"] = windows
            result["preparation"] = preparation
            phases = ["first", "repeat"]
            if pressure is not None:
                phases.append("after_reclaim")
            for phase in phases:
                if phase == "after_reclaim":
                    result["pressure"] = pressure(cid)
                publish(out / "phase.json", dict(arm=ix, phase=phase))
                result[phase] = wave(
                    db,
                    cid,
                    queries,
                    gold,
                    expected,
                    reference,
                    samples=out / f"{ix}-{phase}-ms.json" if ordinal_ab else None,
                )
                publish(out / (str(ix) + ".json"), result)
            if ordinal_ab:
                publish(out / "phase.json", dict(arm=ix, phase="profile"))
                result["diagnostic"] = ordinal_profiles(
                    db, queries, gold, expected, reference
                )
            port = docker("port", cid, "4200/tcp").splitlines()[0]
            result["stats"] = stats(port)
            if check_effort and ix == len(arms) - 1:
                publish(out / "phase.json", dict(arm=ix, phase="effort"))
                check_window_effort(db, queries, gold, expected, cid, out)
        finally:
            docker("stop", "-t", "90", cid)
            if docker("inspect", "-f", "{{.State.ExitCode}}", cid) != "0":
                raise RuntimeError("unclean stop")
            docker("rm", cid)
        publish(out / (str(ix) + ".json"), result)
    publish(out / "phase.json", dict(phase="complete", arms=len(arms)))


def check_window_effort(db, queries, gold, expected, container, out):
    """Paired replay of the previously selected effort after the storage comparison."""
    from types import SimpleNamespace

    from compare import observations
    from postcutover_effort import aggregate, measure, paired

    args = SimpleNamespace(restart_container=container, depth=100, k=20)
    rows = measure(db, queries, gold, args, observations, [50, 46], out, "effort")
    for q, row in zip(queries, rows[50], strict=True):
        if row["pages"] != expected[q["id"]]:
            raise ValueError("default ranking changed in the effort check")
    if any(not row["pages"] for group in rows.values() for row in group):
        raise ValueError("empty effort result")
    publish(
        out / "effort-summary.json",
        dict(
            default=aggregate(rows[50]),
            candidate=aggregate(rows[46]),
            paired=paired(queries, rows[50], rows[46]),
        ),
    )
