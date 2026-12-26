"""Screen reader settings after a complete matched trial. Keep all data on the VM."""

import json
import math
import os
import re
import shutil
import sys
import time
from pathlib import Path

from matched_passage_vm import candidate_image, dense_candidate_settings, docker
from serving_memory import checked_point, sample


def screen_arms():
    base = {
        k: v
        for k, v in dense_candidate_settings().items()
        if not k.startswith("ANTFLY_BENCH_")
    }
    return [
        ("control", base),
        *(
            (f"maps-{mib}", dict(base, ANTFLY_DENSE_ORDINAL_MAP_MIB=mib))
            for mib in (32, 64, 128, 0)
        ),
        ("rss-trim", dict(base, ANTFLY_EXPERIMENT_RSS_TRIM=1)),
        ("control", base),
    ]


def summarize_screen(path):
    """Export only checked aggregates, keeping the two controls distinct."""
    from postcutover_effort import percentile

    def read(name):
        return json.loads((path / name).read_text())

    def counts(row, keys):
        result = {k: row[k] for k in keys}
        if any(type(v) is not int or v < 0 for v in result.values()):
            raise ValueError("invalid reader counters")
        return result

    arms = screen_arms()
    if read("phase.json") != {"phase": "complete", "arms": len(arms)}:
        raise ValueError("incomplete reader screen")
    summary = []
    for i, (name, settings) in enumerate(arms):
        record = read(f"{i}.json")
        if (record["arm"], record["config"], record["settings"]) != (i, name, settings):
            raise ValueError("reader setting mismatch")
        mem = counts(
            record["memory"],
            (
                "RssAnon",
                "ordinal_forward",
                "ordinal_reverse",
                "ordinal_limit",
                "ordinal_bypasses",
                "trim_total",
            ),
        )
        expected = settings.get("ANTFLY_DENSE_ORDINAL_MAP_MIB")
        if (expected is not None and mem["ordinal_limit"] != expected * 2**20) or mem[
            "ordinal_forward"
        ] + mem["ordinal_reverse"] > mem["ordinal_limit"]:
            raise ValueError("reader map budget mismatch")
        arm = dict(arm=i, config=name, memory=mem)
        for phase in ("first", "repeat"):
            measurements = read(f"{i}-{phase}-ms.json")
            wave = record[phase]
            if (
                len(measurements) != 96
                or wave["count"] != 96
                or any(
                    type(x) not in (float, int) or not 0 < x < math.inf
                    for x in measurements
                )
            ):
                raise ValueError("invalid reader cohort")
            latency = {
                f"p{p}_ms": percentile(measurements, p / 100) for p in (50, 95, 99)
            }
            if any(wave[k] != v for k, v in latency.items()):
                raise ValueError("reader latency mismatch")
            arm[phase] = dict(
                count=96, **latency, **counts(wave["io"], ("read_ops", "read_bytes"))
            )
        summary.append(arm)
    return summary


def read_memory(container, settings):
    # Allow the cached metrics snapshot to refresh after both timed passes.
    time.sleep(6)
    row = sample(container)
    limit = settings.get("ANTFLY_DENSE_ORDINAL_MAP_MIB")
    if (
        row.get("probe_enabled") != 0
        or (limit is not None and row["ordinal_limit"] != limit * 2**20)
        or row["ordinal_forward"] + row["ordinal_reverse"] > row["ordinal_limit"]
        or type(row["ordinal_bypasses"]) is not int
        or row["ordinal_bypasses"] < 0
    ):
        raise ValueError("unverified reader memory settings")
    return checked_point(row, 0) | {"ordinal_bypasses": row["ordinal_bypasses"]}


def source_volume(container, image):
    if not re.fullmatch("[a-f0-9]{64}", container) or docker("ps", "-q"):
        raise ValueError("expected an idle guest and a stopped trial")
    (info,) = json.loads(docker("container", "inspect", container))
    (mount,) = info["Mounts"]
    if (
        info["Id"] != container
        or info["Image"] != image
        or info["Config"]["Labels"].get("officeqa.matched") != "1"
        or info["State"]["Status"] != "exited"
        or info["State"]["ExitCode"] != 0
        or mount["Type"] != "volume"
        or mount["Destination"] != "/antflydb"
        or not re.fullmatch("[a-f0-9]{64}", mount["Name"])
        or docker("ps", "-aq", "--no-trunc", "--filter", "volume=" + mount["Name"])
        != container
    ):
        raise ValueError("expected a cleanly stopped, sole-owned trial")
    return mount["Name"]


# Limit cache advice to regular files in the disposable copy. The kernel
# may retain clean pages. Record the advice volume, never claim a cold cache.
_PREPARE = """
import ctypes,json,os,stat
root='/copy'
fd=os.open(root, os.O_RDONLY)
assert ctypes.CDLL(None).syncfs(fd)==0
os.close(fd)
files=size=0
for d,dirs,names,fd in os.fwalk(root, follow_symlinks=False):
    for name in names:
        st=os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):continue
        f=os.open(name, os.O_RDONLY|os.O_NOFOLLOW,dir_fd=fd)
        os.posix_fadvise(f,0,0,os.POSIX_FADV_DONTNEED)
        os.close(f)
        files+=1
        size+=st.st_size
assert files and size
print(json.dumps(dict(files=files,advised_bytes=size)))
"""


def run(root, corpus, workload):
    from retained_posting_ab import compare

    folder = root / "1-antfly"
    protocol = json.loads((root / "protocol.json").read_text())
    if (
        not protocol.get("retained_memory_screen")
        or protocol["order"] != ["antfly"]
        or protocol["pilot"]
        or not os.environ.get("ARCHIVE_ANTFLY_AUTH")
        or json.loads((folder / "exit.json").read_text())
        != dict(code=0, terminal_receipt=True)
    ):
        raise ValueError("expected a completed candidate")
    image = candidate_image(protocol["images"]["antfly"])
    subject = json.loads((folder / "retained-container.json").read_text())["id"]
    original = source_volume(subject, image)
    helper = candidate_image(
        docker("image", "inspect", "python:3.12-alpine", "-f", "{{.Id}}")
    )
    base = ("run", "--pull", "never", "--rm", "--network", "none", "--read-only")
    src = f"type=volume,src={original},dst=/source,readonly,volume-nocopy"
    free = (
        int(
            docker(*base, "--mount", src, helper, "df", "-Pk", "/source")
            .splitlines()[-1]
            .split()[3]
        )
        * 1024
    )
    needed = json.loads((folder / "storage.json").read_text())["after_restart_bytes"]
    if (
        type(needed) is not int
        or needed <= 0
        or min(free, shutil.disk_usage(Path.home()).free) < needed + 12 * 2**30
    ):
        raise ValueError("not enough clone headroom")
    copy = docker("volume", "create", "--label", "officeqa.memory-copy=1")
    if not re.fullmatch("[a-f0-9]{64}", copy) or copy == original:
        raise ValueError("expected a new scratch volume")
    dst = f"type=volume,src={copy},dst=/copy,volume-nocopy"
    try:
        docker(
            *base,
            "--mount",
            src,
            "--mount",
            dst,
            helper,
            "cp",
            "-a",
            "/source/.",
            "/copy/",
        )

        def prepare(volume):
            if volume != copy or docker("ps", "-aq", "--filter", "volume=" + volume):
                raise ValueError("expected an idle scratch volume")
            return json.loads(
                docker(*base, "--mount", dst, helper, "python", "-B", "-c", _PREPARE)
            )

        compare(
            corpus,
            workload,
            folder / "rankings",
            copy,
            image,
            protocol["device"],
            protocol["read_iops"],
            folder / "screen",
            prepare,
            limit=96,
            memory_screen=True,
        )
    finally:
        if (
            not docker("ps", "-aq", "--filter", "volume=" + copy)
            and docker(
                "volume",
                "inspect",
                "-f",
                '{{index .Labels "officeqa.memory-copy"}}',
                copy,
            )
            == "1"
        ):
            docker("volume", "rm", copy)


if __name__ == "__main__":
    run(*(Path(arg) for arg in sys.argv[1:]))
