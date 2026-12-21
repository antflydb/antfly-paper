"""Short, aggregate-only device read sample for the isolated Linux benchmark VM.

Run inside the dedicated guest with a disposable Docker volume ID and seconds.
The private trace instance only records read requests on its backing disk.
Classify a request only if it fits one unchanged FIEMAP extent. File classes
are proxies for work, particularly for the primary store, which has many uses.
"""

import argparse
import bisect
import collections
import fcntl
import json
import os
import re
import struct
import time
import uuid
from pathlib import Path

HEADER = struct.Struct("=QQIIII")
EXTENT = struct.Struct("=QQQQQIIII")
READ = re.compile(
    r"block_rq_issue:\s+(\d+,\d+)\s+R\S*\s+\d+\s+\([^)]*\)\s+(\d+) \+ (\d+)"
)


def category(path):
    parts = path.parts
    if path.suffix == ".afps" or "posting-segments" in parts:
        return "postings"
    if path.suffix == ".afvb":
        return "vector_blocks"
    if "source-vectors" in parts or "vector-blocks" in parts:
        return "vector_other"
    if any(p.startswith("full_text_index_v") for p in parts):
        return "text"
    if "indexes" in parts:
        return "other_index"
    if "table-db" in parts:
        return "table_other"
    return "other"


def extents(root, offset):
    """Do not sync, read file contents, or assign delayed and unwritten blocks."""
    result = set()
    device = root.stat().st_dev
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            continue
        try:
            if os.fstat(fd).st_dev != device:
                continue
            label = category(path.relative_to(root))
            start = 0
            while True:
                data = bytearray(HEADER.size + EXTENT.size * 256)
                HEADER.pack_into(data, 0, start, (1 << 64) - 1 - start, 0, 0, 256, 0)
                fcntl.ioctl(fd, 0xC020660B, data, True)  # FS_IOC_FIEMAP
                count = HEADER.unpack_from(data)[3]
                if not count:
                    break
                for i in range(count):
                    entry = EXTENT.unpack_from(data, HEADER.size + i * EXTENT.size)
                    logical, physical, length = entry[:3]
                    flags = entry[5]
                    if logical + length <= start:
                        raise ValueError("non-advancing FIEMAP")
                    start = logical + length
                    if flags & ~1 or physical % 512 or length % 512:
                        continue
                    sector = offset + physical // 512
                    result.add((sector, sector + length // 512, label))
                if flags & 1:
                    break
        finally:
            os.close(fd)
    return result


def summarize(events, stable):
    spans = sorted(stable)
    if any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
        raise ValueError("ambiguous device extents")
    starts = [s[0] for s in spans]
    counts = collections.Counter()
    sizes = collections.Counter()
    files = collections.Counter()
    for a, b, label in spans:
        files[label] += (b - a) * 512
    for sector, count in events:
        i = bisect.bisect_right(starts, sector) - 1
        label = (
            spans[i][2]
            if i >= 0 and sector + count <= spans[i][1]
            else "unmapped_or_cross_extent"
        )
        counts[label] += 1
        sizes[label] += count * 512
    return dict(reads=counts, read_bytes=sizes, mapped_bytes=files)


def sample(root, seconds):
    device = root.stat().st_dev
    block = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}")
    offset = 0
    if (block / "partition").exists():
        offset = int((block / "start").read_text())
        block = block.resolve().parent
    major, minor = map(int, (block / "dev").read_text().split(":"))
    before = extents(root, offset)
    trace = Path("/sys/kernel/tracing/instances") / ("afbench-" + uuid.uuid4().hex)
    trace.mkdir()
    switch = trace / "tracing_on"
    event = trace / "events/block/block_rq_issue"
    requests = []
    try:
        switch.write_text("0")
        (trace / "buffer_size_kb").write_text("8192")
        (event / "filter").write_text(f'dev == {(major << 20) | minor} && rwbs ~ "R*"')
        (event / "enable").write_text("1")
        start = time.monotonic()
        stats = list(map(int, (block / "stat").read_text().split()))
        switch.write_text("1")
        time.sleep(seconds)
        switch.write_text("0")
        final = list(map(int, (block / "stat").read_text().split()))
        elapsed = time.monotonic() - start
        for file in trace.glob("per_cpu/cpu*/stats"):
            if any(
                int(v)
                for v in re.findall(
                    r"(?m)^(?:overrun|dropped events):\s*(\d+)", file.read_text()
                )
            ):
                raise RuntimeError("trace overflow")
        with (trace / "trace").open() as stream:
            for line in stream:
                if "block_rq_issue:" not in line:
                    continue
                match = READ.search(line)
                if not match or match[1] != f"{major},{minor}":
                    raise RuntimeError("unexpected device event")
                requests.append((int(match[2]), int(match[3])))
    finally:
        try:
            switch.write_text("0")
            (event / "enable").write_text("0")
        finally:
            trace.rmdir()
    result = summarize(requests, before & extents(root, offset))
    return dict(
        seconds=elapsed,
        device_completed=final[0] - stats[0],
        device_bytes=(final[2] - stats[2]) * 512,
        **result,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("volume")
    parser.add_argument("seconds", type=int, choices=range(1, 31))
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{64}", args.volume):
        raise ValueError("expected disposable volume ID")
    root = Path("/var/lib/docker/volumes") / args.volume / "_data"
    if root.resolve(strict=True) != root:
        raise ValueError("unexpected volume path")
    print(json.dumps(sample(root, args.seconds)))
