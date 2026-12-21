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


def flags(refill, sample):
    # Sampling alone is the negative control. The reader gates sampling on refill.
    return [
        "-e",
        f"ANTFLY_EXPERIMENT_REFILL_EVICTED_POSTINGS={int(refill)}",
        "-e",
        f"ANTFLY_EXPERIMENT_SAMPLE_POSTING_RESIDENCY={int(sample)}",
    ]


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


def wave(db, container, queries, gold, expected, reference):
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
    return dict(
        count=len(durations),
        p50_ms=percentile(durations, 0.50),
        p95_ms=percentile(durations, 0.95),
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
):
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
    for ix, (refill, sample) in enumerate(ARMS):
        if docker("ps", "-q"):
            raise ValueError("guest busy")
        preparation = prepare(volume)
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
            *flags(refill, sample),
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
            result["preparation"] = preparation
            phases = ["first", "repeat"]
            if pressure is not None:
                phases.append("after_reclaim")
            for phase in phases:
                if phase == "after_reclaim":
                    result["pressure"] = pressure(cid)
                publish(out / "phase.json", dict(arm=ix, phase=phase))
                result[phase] = wave(db, cid, queries, gold, expected, reference)
                publish(out / (str(ix) + ".json"), result)
            port = docker("port", cid, "4200/tcp").splitlines()[0]
            result["stats"] = stats(port)
        finally:
            docker("stop", "-t", "90", cid)
            if docker("inspect", "-f", "{{.State.ExitCode}}", cid) != "0":
                raise RuntimeError("unclean stop")
            docker("rm", cid)
        publish(out / (str(ix) + ".json"), result)
    publish(out / "phase.json", dict(phase="complete", arms=len(ARMS)))
