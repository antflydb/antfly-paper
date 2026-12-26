"""Verify a completed timing arm against the same tree without ordinal caching.

The matched runner starts this check only after stopping its own disposable
container and closing all measurement windows. Raw inputs stay on the host.
"""

import json
import re
import sys
from contextlib import contextmanager
from pathlib import Path

from first_dense import capture
from matched_passage_vm import check_cap, docker, verify_candidate
from native_documents import publish
from retained_posting_ab import check_response, open_subject


def uncached(settings):
    controls = {
        "ANTFLY_EXPERIMENT_" + name: 0
        for name in (
            "SNAPSHOT_ORDINAL_RANGES",
            "SNAPSHOT_ORDINAL_WINDOWS",
            "ORDINAL_SCOPE",
            "ORDINAL_FIRST_FILL",
        )
    }
    if settings.get("ANTFLY_EXPERIMENT_SNAPSHOT_ORDINAL_WINDOWS") != 1:
        raise ValueError("control requires a window-enabled timing run")
    return settings | controls


def verify_pages(db, queries, gold, expected):
    if len(expected) != 408 or list(expected) != [q["id"] for q in queries]:
        raise ValueError("incomplete or reordered dense cohort")
    lookups = 0
    for q in queries:
        reply = db.query(q, q["b"], "dense", 100, profile=True)
        hits = [(h["_id"], h["_source"]["page"]) for h in reply["hits"]["hits"]]
        check_response(q, hits, gold, expected)
        stats = capture(reply)
        if stats.get("ordinal_cache_hits") or stats.get("ordinal_window_lookups"):
            raise ValueError("ordinal cache active in control")
        lookups += stats.get("ordinal_lookups", 0)
    if not lookups:
        raise ValueError("control did not exercise ordinal mapping")
    return dict(ordered_page_matches=len(queries), ordinal_lookups=lookups)


def control_receipt(settings, data):
    if (
        data["settings"] != uncached(settings)
        or data["ordered_page_matches"] != 408
        or type(data["ordinal_lookups"]) is not int
        or data["ordinal_lookups"] <= 0
    ):
        raise ValueError("invalid ordinal control receipt")
    return {k: data[k] for k in ("ordered_page_matches", "ordinal_lookups")}


def validate_parent(source, folder, marker):
    def read(path):
        return json.loads(path.read_text())

    protocol = read(folder.parent / "protocol.json")
    image = protocol["images"]["antfly"]
    if (
        not re.fullmatch("[a-f0-9]{64}", source)
        or not re.fullmatch("sha256:[a-f0-9]{64}", image)
        or not protocol.get(marker)
        or not protocol.get("candidate_timing")
        or protocol["measurement_settings"] != read(folder / "applied.json")
        or docker(
            "inspect", "-f", '{{index .Config.Labels "officeqa.matched"}}', source
        )
        != "1"
        or docker("inspect", "-f", "{{.Image}}", source) != image
        or docker("inspect", "-f", "{{.State.Status}}:{{.State.ExitCode}}", source)
        != "exited:0"
        or docker("ps", "-q")
    ):
        raise RuntimeError("expected the cleanly stopped timing subject")
    mounts = json.loads(docker("inspect", "-f", "{{json .Mounts}}", source))
    if (
        len(mounts) != 1
        or mounts[0]["Type"] != "volume"
        or mounts[0]["Destination"] != "/antflydb"
        or not re.fullmatch("[a-f0-9]{64}", mounts[0]["Name"])
        or docker("ps", "-aq", "--no-trunc", "--filter", "volume=" + mounts[0]["Name"])
        != source
    ):
        raise RuntimeError("expected the timing subject's sole disposable volume")
    return protocol


def cohort(folder, corpus, workload):
    def read(path):
        return json.loads(path.read_text())

    queries = [
        q for q in read(corpus / "queries.json") if q["phase"] == "after-schema-change"
    ]
    expected = read(folder / "rankings/b-after-schema-change-dense.json")
    gold = read(workload / "judgments.json")
    if len(expected) != 408 or list(expected) != [q["id"] for q in queries]:
        raise ValueError("incomplete or reordered dense cohort")
    return queries, expected, gold


@contextmanager
def reader(source, folder, protocol, settings, queries, readers):
    image = protocol["images"]["antfly"]
    cid = docker(
        "run",
        "-d",
        "--label",
        "officeqa.ordinal-control=1",
        "--device-read-iops",
        f"{protocol['device']}:{protocol['read_iops']}",
        "--ulimit",
        "nofile=65536:65536",
        "-p",
        "127.0.0.1::8080",
        "--volumes-from",
        source,
        *[arg for k, v in settings.items() for arg in ("-e", f"{k}={v}")],
        image,
        "standalone",
        "--host",
        "0.0.0.0",
        "--port",
        "8080",
        "--auth",
        "true",
        "--health",
        "false",
        "--data-dir",
        "/antflydb",
    )
    try:
        verify_candidate(cid, image, settings)
        check_cap(
            docker("exec", cid, "cat", "/sys/fs/cgroup/io.max"),
            json.loads((folder / "device.json").read_text())["capped_device"],
            protocol["read_iops"],
        )
        yield cid, open_subject(cid, readers, queries)
    finally:
        docker("stop", "-t", "90", cid)
        status = docker("inspect", "-f", "{{.State.ExitCode}}", cid)
        docker("rm", cid)
    if status != "0":
        raise RuntimeError("unclean control shutdown")


def run(source, folder, corpus, workload):
    protocol = validate_parent(source, folder, "verify_ordinal_control")
    settings = uncached(protocol["measurement_settings"])
    queries, expected, gold = cohort(folder, corpus, workload)
    with reader(source, folder, protocol, settings, queries, {}) as (_, db):
        receipt = dict(settings=settings, **verify_pages(db, queries, gold, expected))
    publish(folder / "ordinal-control.json", receipt)


if __name__ == "__main__":
    run(sys.argv[1], *map(Path, sys.argv[2:]))
