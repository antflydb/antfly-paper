"""Same-tree comparison on the timing runner's own disposable volume.

The timed migration has already ended. Each reader reopens that volume,
retaining the guest page cache. These are process restarts, not cold disk
runs. Keep candidate IDs, questions, and per-query measurements private.
"""

import json
import math
import sys
import time
from pathlib import Path

from lifecycle import counters, difference
from matched_passage_vm import ordinal_settings
from native_documents import publish
from ordinal_control import cohort, reader, validate_parent
from postcutover_effort import question_key
from retained_posting_ab import _paired_p95, ordinal_profiles, snapshot, wave

BASE = "shipping"
FILL = "expanded-fill"
EXTRAS = ("interleaved", "prefix")
PASSES = ("first", "repeat")


def schedule(probe):
    # Freeze the decision after the first expanded-fill pass. Do not run
    # extra arms when ordinal work has already disappeared from the tail.
    if (
        probe["counter_probes"] != 408
        or probe["detailed_probes"] != 408
        or probe["range_probes"] != 408
        or probe["reported"] != 408
        or not probe["ordinal_lookups"]
    ):
        raise ValueError("incomplete ordinal profile")
    forward = (BASE, FILL)
    if (
        probe["ordinal_p95_ms"] >= 25
        or probe["ordinal_cache_hits"] < 0.98 * probe["ordinal_lookups"]
    ):
        forward += ("interleaved",)
        if probe["window_lookups"] < probe["ordinal_lookups"]:
            forward += ("prefix",)
    return forward + forward[::-1]


def paired(out, queries, names):
    # All arms measure exactly the same questions in both directions.
    # Keep all filter variants of a question together when resampling.
    groups = {}
    for i, q in enumerate(queries):
        groups.setdefault(question_key(q), []).append(i)
    if len(groups) != 90 or len(queries) != 408:
        raise ValueError("unexpected question cohort")
    if names not in (
        (BASE, FILL, FILL, BASE),
        (BASE, FILL, "interleaved", "interleaved", FILL, BASE),
        (BASE, FILL, *EXTRAS, *EXTRAS[::-1], FILL, BASE),
    ):
        raise ValueError("incomplete mirrored study")
    report = {}
    for i in range(1, len(names) // 2):
        j = 0 if i == 1 else 1
        result = dict(control=names[j])
        for phase in PASSES:
            series = [
                json.loads((out / f"{k}-{phase}-ms.json").read_text())
                for k in (j, i, len(names) - 1 - i, len(names) - 1 - j)
            ]
            if any(
                len(row) != 408
                or any(
                    type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                    for v in row
                )
                for row in series
            ):
                raise ValueError("invalid latency sample")
            result[phase] = _paired_p95(series, (1, 2), list(groups.values()))
        report[names[i]] = result
    return report


def idle(cid):
    start = snapshot(cid)
    before = counters(cid)
    clock = time.monotonic()
    time.sleep(60)
    elapsed = time.monotonic() - clock
    return dict(
        seconds=elapsed,
        before=start,
        io=difference(before, counters(cid)),
        after=snapshot(cid),
    )


def run(source, folder, corpus, workload):
    queries, expected, gold = cohort(folder, corpus, workload)
    readers, reference = {}, {}
    out = folder / "ordinal-study"
    out.mkdir()
    names = (BASE, FILL)
    i = 0
    while i < len(names):
        protocol = validate_parent(source, folder, "ordinal_study")
        arm = protocol.get("ordinal_timing")
        if arm not in (BASE, FILL) or protocol[
            "measurement_settings"
        ] != ordinal_settings(arm):
            raise ValueError("unexpected parent settings")
        settings = ordinal_settings(names[i])
        item = dict(arm=names[i], settings=settings)
        publish(out / "phase.json", dict(arm=i, phase="opening"))
        with reader(source, folder, protocol, settings, queries, readers) as (cid, db):
            for phase in PASSES:
                publish(out / "phase.json", dict(arm=i, phase=phase))
                item[phase] = wave(
                    db,
                    cid,
                    queries,
                    gold,
                    expected,
                    reference,
                    samples=out / f"{i}-{phase}-ms.json",
                )
                publish(out / f"{i}.json", item)
            publish(out / "phase.json", dict(arm=i, phase="idle"))
            item["idle"] = idle(cid)
            publish(out / "phase.json", dict(arm=i, phase="profile"))
            profile = ordinal_profiles(db, queries, gold, expected, reference, step=1)
            item["profile"] = profile
            observed = schedule(profile)
            if i == 1:
                names = observed
        item["clean_shutdown"] = True
        publish(out / f"{i}.json", item)
        i += 1
    publish(out / "paired.json", paired(out, queries, names))
    publish(out / "phase.json", dict(arms=i, phase="complete"))


if __name__ == "__main__":
    run(sys.argv[1], *map(Path, sys.argv[2:]))
