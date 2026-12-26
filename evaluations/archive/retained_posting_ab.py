"""Offline, private-host reader comparison for a stopped disposable Antfly volume.

Start with an archived, verified database and a disposable working volume.
Supply normal benchmark authentication through ARCHIVE_ANTFLY_AUTH. Do not
pass credentials on the command line or store them in reports.
"""

import json
import math
import os
import random
import re
import subprocess
import time
from pathlib import Path
from urllib.request import urlopen

from engines import Antfly, call
from lifecycle import counters, difference
from native_documents import publish
from postcutover_effort import percentile, question_key

_FORWARD = ((False, False), (True, False), (True, True), (False, True))
ARMS = _FORWARD + _FORWARD[::-1]
ORDINAL_ARMS = (False, True, True, False)
# Finish on windows so the optional effort diagnostic runs after all timings.
WINDOW_ARMS = (True, False, False, True)

# Hold the frozen inputs and foreground workload constant. The small sweep
# selects a candidate. Only the separate full comparison repeats both arms.
IDENTITY_ARMS = {
    "control": {},
    "windows": {"SNAPSHOT_ORDINAL_WINDOWS": 1},
    "expanded": {"SNAPSHOT_ORDINAL_WINDOWS": 1, "ORDINAL_EXPAND": 1},
    "two-way": {"SNAPSHOT_ORDINAL_WINDOWS": 1, "ORDINAL_TWO_WAY": 1},
    "compact64": {"SNAPSHOT_ORDINAL_WINDOWS": 1, "ORDINAL_MIB": 64},
    "compact128": {"SNAPSHOT_ORDINAL_WINDOWS": 1, "ORDINAL_MIB": 128},
}
_PARTIAL = dict(IDENTITY_ARMS["expanded"], ORDINAL_PARTIAL=1)
IDENTITY_ARMS.update(
    {
        "partial": _PARTIAL,
        "partial64": dict(_PARTIAL, ORDINAL_MIB=64),
        "partial128": dict(_PARTIAL, ORDINAL_MIB=128),
        "shift": dict(_PARTIAL, ORDINAL_MIB=64, LSM_RELEASE_MIB=128),
        "shift-posting": dict(
            _PARTIAL, ORDINAL_MIB=64, LSM_RELEASE_MIB=128, HOT_POSTING_MIB=320
        ),
    }
)

# The short screen may not fill the LSM cache. Change one setting at a
# time on all 408 requests, holding partial fills off throughout. The
# initial series alone cannot establish a paired change.
_LARGER = dict(IDENTITY_ARMS["expanded"], ORDINAL_MIB=64)
_SHIFTED = dict(_LARGER, LSM_RELEASE_MIB=128)
MEMORY_ARMS = {
    "expanded64": _LARGER,
    "expanded64-shift": _SHIFTED,
    "expanded64-posting": dict(_SHIFTED, HOT_POSTING_MIB=320),
}
# Reverse each adjacent pair independently. The larger posting allowance
# must never enter the LSM cache comparison.
MEMORY_REVERSE = {
    "expanded64-shift": _SHIFTED,
    "expanded64": _LARGER,
}
POSTING_REVERSE = {
    "expanded64-posting": MEMORY_ARMS["expanded64-posting"],
    "expanded64-shift": _SHIFTED,
}
# Keep the lower threshold and the original 32 MiB ceiling fixed. The
# compact-page two-way screen never reached the aligned lookup path.
OVERLAP_ARMS = {
    "partial": _PARTIAL,
    "expanded-two-way": dict(IDENTITY_ARMS["expanded"], ORDINAL_TWO_WAY=1),
    "partial-two-way": dict(_PARTIAL, ORDINAL_TWO_WAY=1),
}


# Each adjacent pair changes a single decision. The last two controls
# separate the LSM and posting changes from the ordinal representation.
_PRESSURE = {
    "lsm-posting": {"LSM_RELEASE_MIB": 128, "HOT_POSTING_MIB": 320},
    "lsm": {"LSM_RELEASE_MIB": 128},
    "control": {},
    "windows": IDENTITY_ARMS["windows"],
    "expanded": IDENTITY_ARMS["expanded"],
    **MEMORY_ARMS,
}
PRESSURE_ORDER = tuple(_PRESSURE) + tuple(reversed(_PRESSURE))


def identity_controls(names, limit):
    if limit == 96 and names and tuple(names) == PRESSURE_ORDER:
        return [dict({"HOT_POSTING_MIB": 256}, **_PRESSURE[name]) for name in names]
    for series in (MEMORY_ARMS, MEMORY_REVERSE, POSTING_REVERSE, OVERLAP_ARMS):
        if limit == 408 and names and list(names) == list(series):
            return [
                dict({"HOT_POSTING_MIB": 256}, **options) for options in series.values()
            ]
    if (
        not names
        or any(name not in IDENTITY_ARMS for name in names)
        or limit not in (96, 408)
    ):
        raise ValueError("invalid identity comparison")
    if limit == 408 and (
        len(names) != 4
        or names[0] != "control"
        or names[3] != "control"
        or names[1] != names[2]
        or names[1] == "control"
    ):
        raise ValueError("expected two matched pairs")
    return [dict({"HOT_POSTING_MIB": 256}, **IDENTITY_ARMS[name]) for name in names]


def identity_flags(options):
    return [
        item
        for key, value in options.items()
        for item in ("-e", f"ANTFLY_EXPERIMENT_{key}={value}")
    ]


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


def open_subject(container, readers, queries, expected_rows=3901463):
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
            if set(db.indexed_counts().values()) == {expected_rows}:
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


def ordinal_profiles(db, queries, gold, expected, reference, step=17):
    """Probe the same 24 positions outside the timed passes."""
    snapshots = 0
    reported = lookups = cache_hits = 0
    windows = partial = detailed = 0
    ranges = range_probes = 0
    # One request can resolve multiple selections. Attribute a hit to a
    # representation only if all its lookups used the same representation.
    routes = {}
    ms = []
    for q in queries[::step]:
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
            n = profile.get("ordinal_range_lookups")
            if n is not None:
                if type(n) is not int or not 0 <= n <= total - hits:
                    raise ValueError("invalid ordinal range counters")
                ranges += n
                range_probes += 1
            win = profile.get("ordinal_window_lookups")
            part = profile.get("ordinal_partial_hits")
            if win is not None or part is not None:
                if (
                    type(win) is not int
                    or type(part) is not int
                    or not 0 <= part <= win <= total
                    or part > hits
                ):
                    raise ValueError("invalid window counters")
                detailed += 1
                windows += win
                partial += part
                if total:
                    route = (
                        "compact" if not win else "aligned" if win == total else "mixed"
                    )
                    counts = routes.setdefault(
                        route, dict(probes=0, lookups=0, hits=0, partial=0)
                    )
                    counts["probes"] += 1
                    counts["lookups"] += total
                    counts["hits"] += hits
                    counts["partial"] += part
        ns = profile.get("constraint_ordinals_ns")
        if type(ns) is int and ns >= 0:
            ms.append(ns / 1e6)
    return dict(
        probes=len(queries[::step]),
        counter_probes=reported,
        detailed_probes=detailed,
        mapping_routes=routes,
        window_lookups=windows,
        range_probes=range_probes,
        range_lookups=ranges,
        partial_hits=partial,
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
    identity_arms=None,
    memory_screen=False,
    expected_rows=3901463,
):
    if expected_rows != 3901463 and not (
        expected_rows == 1048576 and tuple(identity_arms or ()) == PRESSURE_ORDER
    ):
        raise ValueError("prefix only supported by the pressure diagnostic")
    controls = None
    if memory_screen:
        from retained_memory_screen import screen_arms

        if (
            identity_arms is not None
            or ordinal_ab
            or window_ab
            or check_effort
            or pressure is not None
            or limit != 96
        ):
            raise ValueError("independent memory screen required")
        screen = screen_arms()
    if identity_arms is not None:
        if check_effort or window_ab or ordinal_ab:
            raise ValueError("independent identity experiment required")
        controls = identity_controls(identity_arms, limit)
        if (tuple(identity_arms) == PRESSURE_ORDER) != (pressure is not None):
            raise ValueError("pressure requires the complete mirrored schedule")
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
    if controls is not None:
        arms = [(True, False, True)] * len(controls)
    if memory_screen:
        arms = [(True, False, None)] * len(screen)
    for ix, (refill, sample, ordinal) in enumerate(arms):
        if docker("ps", "-q"):
            raise ValueError("guest busy")
        preparation = prepare(volume)
        windows = WINDOW_ARMS[ix] if window_ab else None
        if memory_screen:
            name, settings = screen[ix]
            options = [
                item
                for key, value in settings.items()
                for item in ("-e", f"{key}={value}")
            ]
        else:
            options = [
                *(
                    identity_flags(controls[ix])
                    if controls
                    else ["-e", "ANTFLY_EXPERIMENT_HOT_POSTING_MIB=256"]
                ),
                "-e",
                "ANTFLY_EXPERIMENT_DENSE_REPLAY_SUBTREES=1",
                *([] if controls else flags(refill, sample, ordinal, windows)),
            ]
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
            *options,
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
            if memory_screen:
                from matched_passage_vm import verify_candidate

                verify_candidate(cid, image, settings)
            db = open_subject(cid, readers, queries, expected_rows)
            first = db.search(queries[-1], queries[-1]["b"], "dense", 100)
            check_response(queries[-1], first, gold, expected)
            if (
                memory_screen
                and reference.setdefault(queries[-1]["id"], first) != first
            ):
                raise ValueError("startup ordered candidate mismatch")
            result = dict(
                arm=ix, refill=refill, sample=sample, startup=time.monotonic() - t
            )
            if ordinal_ab:
                result["ordinal"] = ordinal
                if window_ab:
                    result["windows"] = windows
            if memory_screen:
                result = dict(
                    arm=ix, config=name, settings=settings, startup=result["startup"]
                )
            if controls:
                result["config"] = identity_arms[ix]
                result["settings"] = controls[ix]
                if pressure is not None:
                    port = docker("port", cid, "4200/tcp").splitlines()[0]
                    result["fixture_rows"] = expected_rows
                    result["startup_stats"] = stats(port)
            result["preparation"] = preparation
            phases = ["first", "repeat"]
            if pressure is not None:
                phases.append("after_reclaim")
            for phase in phases:
                if phase == "after_reclaim":
                    if controls:
                        result["before_pressure_stats"] = stats(port)
                    result["pressure"] = pressure(cid)
                    if controls:
                        check_pressure(result["pressure"])
                publish(out / "phase.json", dict(arm=ix, phase=phase))
                result[phase] = wave(
                    db,
                    cid,
                    queries,
                    gold,
                    expected,
                    reference,
                    samples=out / f"{ix}-{phase}-ms.json"
                    if ordinal_ab or controls or memory_screen
                    else None,
                )
                publish(out / (str(ix) + ".json"), result)
            if memory_screen:
                from retained_memory_screen import read_memory

                result["memory"] = read_memory(cid, settings)
            if controls and pressure is not None:
                result["after_pressure_stats"] = stats(port)
            if ordinal_ab or controls:
                publish(out / "phase.json", dict(arm=ix, phase="profile"))
                result["diagnostic"] = ordinal_profiles(
                    db, queries, gold, expected, reference, len(queries) // 24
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


def check_pressure(pressure):
    if any(
        type(pressure[k]) is not int for k in ("before", "after", "requested")
    ) or not (0 < pressure["after"] < pressure["before"] and pressure["requested"] > 0):
        raise ValueError("no measured cgroup reclaim")


def summarize_identity(out, names, limit):
    def read(name):
        return json.loads((out / name).read_text())

    controls = identity_controls(names, limit)
    if read("phase.json") != dict(phase="complete", arms=len(names)):
        raise ValueError("incomplete identity run")
    rows = []
    fixture_rows = None
    for index, config in enumerate(names):
        record = read(f"{index}.json")
        if (
            record["arm"] != index
            or record["config"] != config
            or record["settings"] != controls[index]
        ):
            raise ValueError("identity setting mismatch")
        stats = record["diagnostic"]
        if (
            any(
                stats[k] != 24
                for k in (
                    "probes",
                    "detailed_probes",
                    "counter_probes",
                    "snapshot_routes",
                )
            )
            or any(
                type(stats[k]) is not int
                for k in (
                    "ordinal_lookups",
                    "ordinal_cache_hits",
                    "window_lookups",
                    "partial_hits",
                )
            )
            or not 0 < stats["ordinal_lookups"]
            or not 0
            <= stats["partial_hits"]
            <= stats["window_lookups"]
            <= stats["ordinal_lookups"]
            or not stats["partial_hits"]
            <= stats["ordinal_cache_hits"]
            <= stats["ordinal_lookups"]
        ):
            raise ValueError("missing or inconsistent snapshot counters")
        phases = ["first", "repeat"]
        extra = {}
        if tuple(names) == PRESSURE_ORDER:
            if fixture_rows is None:
                fixture_rows = record["fixture_rows"]
            if (
                fixture_rows not in (1048576, 3901463)
                or fixture_rows != record["fixture_rows"]
            ):
                raise ValueError("inconsistent pressure fixture")
            check_pressure(record["pressure"])
            phases.append("after_reclaim")
            extra = dict(
                reclaimed=record["pressure"]["before"] - record["pressure"]["after"],
                after_reclaim=record["after_reclaim"]["p95_ms"],
                read_ops=record["after_reclaim"]["io"]["read_ops"],
                read_bytes=record["after_reclaim"]["io"]["read_bytes"],
            )
        for phase in phases:
            samples = read(f"{index}-{phase}-ms.json")
            report = record[phase]
            if (
                len(samples) != limit
                or report["count"] != limit
                or not all(0 < t < math.inf for t in samples)
                or max(samples) != report["max_ms"]
                or any(
                    percentile(samples, p / 100) != report[f"p{p}_ms"]
                    for p in (50, 95, 99)
                )
            ):
                raise ValueError("invalid identity timings")
        rows.append(
            dict(
                config=config,
                first=record["first"]["p95_ms"],
                repeat=record["repeat"]["p95_ms"],
                hits=stats["ordinal_cache_hits"],
                lookups=stats["ordinal_lookups"],
                windows=stats["window_lookups"],
                partial=stats["partial_hits"],
                **extra,
            )
        )
    report = dict(queries_per_pass=limit, runs=rows)
    if fixture_rows is not None:
        report["fixture_rows"] = fixture_rows
    return report


def paired_pressure(out, queries):
    """Report the same restored-index setting change in both execution orders."""
    if len(queries) != 408 or len({q["id"] for q in queries}) != 408:
        raise ValueError("expected the full frozen schedule")
    checked = summarize_identity(out, PRESSURE_ORDER, 96)
    groups = {}
    for i in range(96):
        q = queries[i * len(queries) // 96]
        groups.setdefault(question_key(q), []).append(i)
    if len(groups) < 2:
        raise ValueError("insufficient distinct questions")
    results = []
    # Each pair differs by one variable. Orient the first two comparisons
    # so a positive change always indicates slower search with the setting on.
    for off, on in [(1, 0), (2, 1), (2, 3), (3, 4), (4, 5), (5, 6), (6, 7)]:
        positions = (off, on, 15 - on, 15 - off)
        change = dict(control=PRESSURE_ORDER[off], candidate=PRESSURE_ORDER[on])
        for phase in ("first", "repeat", "after_reclaim"):
            samples = [
                json.loads((out / f"{i}-{phase}-ms.json").read_text())
                for i in positions
            ]
            change[phase] = _paired_p95(samples, (1, 2), list(groups.values()))
        results.append(change)
    return dict(
        fixture_rows=checked["fixture_rows"], questions=len(groups), comparisons=results
    )


def paired_latency(
    out,
    queries,
    *,
    candidate=None,
    windows=False,
    memory_reverse=None,
    posting_reverse=None,
):
    """Question-clustered intervals conditional on the four observed runs.

    Supply the same ordered post-change queries as compare(). Return only
    aggregate ratios. The 96-request screening schedule has no matched pairs.
    """
    if len(queries) != 408 or len({q["id"] for q in queries}) != 408:
        raise ValueError("expected the full frozen schedule")
    receipts = [(out, i) for i in range(4)]
    if memory_reverse is not None or posting_reverse is not None:
        if (
            candidate is not None
            or windows
            or (memory_reverse is not None and posting_reverse is not None)
        ):
            raise ValueError("choose only one comparison")
        summarize_identity(out, list(MEMORY_ARMS), 408)
        if posting_reverse is not None:
            reverse, names, start = posting_reverse, POSTING_REVERSE, 1
        else:
            reverse, names, start = memory_reverse, MEMORY_REVERSE, 0
        summarize_identity(reverse, list(names), 408)
        receipts = [(out, start), (out, start + 1), (reverse, 0), (reverse, 1)]
    elif candidate is not None:
        if windows:
            raise ValueError("choose only one comparison")
        summarize_identity(out, ["control", candidate, candidate, "control"], 408)
    else:
        summarize_ordinals(out, windows=windows)
    enabled = (0, 3) if windows else (1, 2)
    groups = {}
    for i, q in enumerate(queries):
        groups.setdefault(question_key(q), []).append(i)
    if len(groups) != 90:
        raise ValueError("unexpected question count")
    return {
        phase: _paired_p95(
            [
                json.loads((root / f"{i}-{phase}-ms.json").read_text())
                for root, i in receipts
            ],
            enabled,
            list(groups.values()),
        )
        for phase in ("first", "repeat")
    }


def _paired_p95(samples, enabled, groups):
    def change(indices):
        p95 = [percentile([row[i] for i in indices], 0.95) for row in samples]
        # Pair adjacent runs in each order. Resample the same questions
        # across runs, retaining all filter variants of each selected question.
        return math.sqrt(math.prod(p95[i] / p95[i ^ 1] for i in enabled)) - 1

    rng = random.Random(19)
    draws = [
        change([i for group in rng.choices(groups, k=len(groups)) for i in group])
        for _ in range(3000)
    ]
    return dict(
        change=change(range(len(samples[0]))),
        ci95=[percentile(draws, p) for p in (0.025, 0.975)],
    )
