"""Untimed clean-restart check for the disposable matched passage subjects."""

import re
import subprocess
import time

from engines import OpenSearch, Pg, Vespa, call


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def counters(container):
    return {
        "io_stat": docker("exec", container, "cat", "/sys/fs/cgroup/io.stat"),
        "memory_peak_bytes": int(
            docker("exec", container, "cat", "/sys/fs/cgroup/memory.peak")
        ),
    }


def restart(container, engines, expected, probe, *, label="officeqa.matched"):
    if not re.fullmatch("[a-f0-9]{64}", container):
        raise ValueError("expected full disposable container ID")
    pg = isinstance(engines[0], Pg)
    if label not in ("officeqa.lifecycle", "officeqa.matched"):
        raise ValueError("unknown restart subject")
    port = (
        "5432/tcp"
        if pg
        else ("9200/tcp" if isinstance(engines[0], OpenSearch) else "8080/tcp")
    )
    endpoint = docker("port", container, port).splitlines()[0]
    if not endpoint.startswith("127.0.0.1:"):
        raise ValueError("expected a loopback port")
    if (
        docker("inspect", "-f", '{{index .Config.Labels "' + label + '"}}', container)
        != "1"
    ):
        raise ValueError("expected disposable matched subject")
    before = probe()
    if pg:
        import psycopg
        from psycopg.conninfo import make_conninfo

        pools = [
            {tenant: pool.conninfo for tenant, pool in db.readers.items()}
            for db in engines
        ]
        for db in engines:
            db.close()
    start = time.monotonic()
    docker("stop", "-t", "90", container)
    exit_code = int(docker("inspect", "-f", "{{.State.ExitCode}}", container))
    if exit_code != 0 and not (
        isinstance(engines[0], (OpenSearch, Vespa)) and exit_code == 143
    ):
        raise RuntimeError("unclean shutdown")
    stopped = time.monotonic()
    docker("start", container)
    address = docker("port", container, port).splitlines()[0]
    if not address.startswith("127.0.0.1:"):
        raise RuntimeError("unexpected port after restart")
    if not pg:
        for db in engines:
            if isinstance(db, OpenSearch):
                db.url = "http://" + address + "/" + db.name
            elif isinstance(db, Vespa):
                db.url = "http://" + address
            else:
                db.base = "http://" + address
    while True:
        try:
            if pg:
                url = "postgresql://postgres@" + address + "/postgres"
                with psycopg.connect(url, connect_timeout=2) as conn:
                    conn.execute("SELECT 1")
            elif isinstance(engines[0], (OpenSearch, Vespa)):
                engines[0].indexed_counts()
            else:
                call(engines[0].base + "/db/v1/tables", "GET", auth=engines[0].admin)
            break
        except Exception:
            if time.monotonic() - stopped > 180:
                raise
            time.sleep(0.25)
    ready = time.monotonic()
    if pg:
        for db, saved in zip(engines, pools, strict=True):
            db.writer = psycopg.connect(url, autocommit=True)
            for tenant, dsn in saved.items():
                pool = db.reader_pool(
                    make_conninfo(dsn, port=address.split(":")[1]), db.reader_pool_size
                )
                db.readers[tenant] = pool
                pool.open(wait=True)
    counts = []
    for db, n in zip(engines, expected, strict=True):
        while True:
            observed = db.indexed_counts()
            if observed and all(v == n for v in observed.values()):
                counts.append(observed)
                break
            if time.monotonic() - ready > 900:
                raise RuntimeError("generation count changed after restart")
            time.sleep(1)
    after = probe()
    return dict(
        exit_code=exit_code,
        shutdown_s=stopped - start,
        service_ready_s=ready - stopped,
        verified_s=time.monotonic() - stopped,
        counts=counts,
        ordered_page_matches=[a == b for a, b in zip(before, after, strict=True)],
    )
