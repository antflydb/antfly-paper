"""Allocated database directory bytes, sampled outside timed work."""

import shutil
import subprocess
from pathlib import Path


def allocated(engine, container=None, lance=None, antfly="/tmp/archive"):
    if engine == "lance":
        path = Path(lance)
        if not path.exists():
            return 0
        command = ["du", "-sk", str(path)]
    else:
        path = {
            "postgres": "/var/lib/postgresql",
            "antfly": antfly,
            "opensearch": "/usr/share/opensearch/data",
            "vespa": "/opt/vespa/var",
        }[engine]
        command = ["docker", "exec", "-u", "0", container, "du", "-sk", path]
    try:
        return int(subprocess.check_output(command, timeout=90).split()[0]) * 1024
    except (subprocess.SubprocessError, OSError, ValueError, IndexError):
        return None


def storage_metrics(folder):
    import json

    p = folder / "storage.json"
    if not p.is_file():
        return None
    data = json.loads(p.read_text())
    keys = (
        "before_bytes",
        "after_queries_bytes",
        "after_restart_bytes",
        "sampled_peak_filesystem_growth_bytes",
        "sample_count",
    )
    result = {key: data.get(key) for key in keys}
    if any(v is not None and (type(v) is not int or v < 0) for v in result.values()):
        raise ValueError("invalid storage measurement")
    return result


def monitor(container, mount, stop):
    """Sample filesystem occupancy on the exclusive guest without walking files."""
    start = peak = None
    count = 0
    while True:
        try:
            if container is None:
                used = shutil.disk_usage(Path(mount).parent).used
            else:
                used = filesystem_used(container, mount)
            if start is None:
                start = peak = used
            peak = max(peak, used)
            count += 1
        except (subprocess.SubprocessError, OSError, ValueError, IndexError):
            pass  # Expected during restart.
        if stop.wait(15):
            return dict(
                sampled_peak_filesystem_growth_bytes=peak - start if count else None,
                sample_count=count,
            )


def filesystem_used(container, mount):
    output = subprocess.check_output(
        ["docker", "exec", container, "df", "-Pk", mount],
        timeout=8,
        stderr=subprocess.DEVNULL,
    )
    return int(output.splitlines()[-1].split()[2]) * 1024
