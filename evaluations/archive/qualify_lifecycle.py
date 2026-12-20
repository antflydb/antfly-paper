"""Run isolated five-engine trials from the host with one disposable subject at a time."""

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

from engines import call
from native_documents import publish
from qualify import OS, PG, VESPA
from trial_storage import allocated, monitor

HERE = Path(__file__).resolve().parent


def docker(*cmd):
    return subprocess.check_output(["docker", *cmd], text=True).strip()


def run(engine, options):
    if (
        docker("ps", "-q")
        or shutil.disk_usage(Path.home()).free < options.free_gib * 2**30
    ):
        raise RuntimeError("VM not ready")
    root = options.out
    root.mkdir(exist_ok=True)
    out = root / engine
    if out.exists():
        raise ValueError("previous result")
    env = dict(
        os.environ,
        LANCEDB_DISABLE_TELEMETRY="1",
        OPENBLAS_NUM_THREADS="4",
        OMP_NUM_THREADS="4",
    )
    env.pop("ARCHIVE_OS_AUTH", None)
    client = sys.executable
    args = []
    cid = None
    success = False
    try:
        if engine == "lance":
            client = options.lance_python or sys.executable
            endpoint = str(root / "lance-data")
        else:
            args = [
                "run",
                "-d",
                "--label",
                "officeqa.lifecycle=1",
                "--ulimit",
                "nofile=65536:524288",
            ]
            image, port = {
                "antfly": (options.antfly_image, 8080),
                "postgres": (PG, 5432),
                "opensearch": (OS, 9200),
                "vespa": (VESPA, 8080),
            }[engine]
            args += ["-p", "127.0.0.1::" + str(port)]
            if engine == "postgres":
                env["POSTGRES_PASSWORD"] = env["PGPASSWORD"] = secrets.token_hex(32)
                args += ["-e", "POSTGRES_PASSWORD"]
            if engine == "opensearch":
                args += [
                    "-e",
                    "discovery.type=single-node",
                    "-e",
                    "DISABLE_SECURITY_PLUGIN=true",
                    "-e",
                    "DISABLE_INSTALL_DEMO_CONFIG=true",
                    "-e",
                    "OPENSEARCH_JAVA_OPTS=-Xms1g -Xmx1g",
                ]
            if engine == "vespa":
                args += ["-p", "127.0.0.1::19071", "--hostname", "localhost"]
            command = []
            if engine == "antfly":
                env["ANTFLY_BOOTSTRAP_ADMIN_PASSWORD"] = secrets.token_hex(32)
                env["ARCHIVE_ANTFLY_AUTH"] = (
                    "admin:" + env["ANTFLY_BOOTSTRAP_ADMIN_PASSWORD"]
                )
                args += [
                    "-e",
                    "ANTFLY_BOOTSTRAP_ADMIN_PASSWORD",
                    "--mount",
                    "type=volume,destination=/antflydb",
                ]
                command = [
                    "standalone",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "8080",
                    "--health",
                    "false",
                    "--auth",
                    "true",
                    "--data-dir",
                    "/antflydb",
                ]
            cid = subprocess.check_output(
                ["docker", *args, image, *command], env=env, text=True
            ).strip()
            host = docker("port", cid, f"{port}/tcp").splitlines()[0]
            if not host.startswith("127.0.0.1:"):
                raise ValueError("binding")
            endpoint = "http://" + host
            if engine == "postgres":
                import psycopg

                endpoint = "postgresql://postgres@" + host + "/postgres"
            if engine == "vespa":
                env["ARCHIVE_VESPA_CONFIG"] = (
                    "http://" + docker("port", cid, "19071/tcp").splitlines()[0]
                )
            for _ in range(180):
                if docker("inspect", "-f", "{{.State.Running}}", cid) != "true":
                    raise RuntimeError("server stopped")
                try:
                    if engine == "postgres":
                        with psycopg.connect(
                            endpoint, password=env["PGPASSWORD"], connect_timeout=2
                        ) as c:
                            c.execute("SELECT 1")
                    elif engine == "antfly":
                        call(
                            endpoint + "/db/v1/tables",
                            "GET",
                            auth=env["ARCHIVE_ANTFLY_AUTH"],
                        )
                    elif engine == "opensearch":
                        if call(
                            endpoint
                            + "/_cluster/health?wait_for_status=yellow&timeout=3s",
                            "GET",
                        )["status"] not in ("yellow", "green"):
                            raise RuntimeError()
                    elif (
                        call(env["ARCHIVE_VESPA_CONFIG"] + "/state/v1/health", "GET")[
                            "status"
                        ]["code"]
                        != "up"
                    ):
                        raise RuntimeError()
                    break
                except Exception:
                    time.sleep(1)
            else:
                raise TimeoutError()

        args = [
            client,
            "-Bu",
            HERE / "compare.py",
            engine,
            "--endpoint",
            endpoint,
            "--corpus",
            options.corpus,
            "--workload",
            options.workload,
            "--out",
            out,
            "--retrieval-only",
            "--lifecycle",
        ]
        if cid:
            args += ["--lifecycle-container", cid]
        if engine == "postgres":
            args.append("--pg-any-lexeme")
        if engine == "antfly":
            args += ["--access", "api_key"]
        if engine == "lance" and Path(endpoint).exists():
            raise ValueError("use a clean Lance database")
        before = allocated(engine, cid, endpoint, antfly="/antflydb")
        stop = Event()
        with ThreadPoolExecutor(1) as pool:
            job = pool.submit(
                monitor,
                cid,
                endpoint
                if not cid
                else {
                    "antfly": "/antflydb",
                    "postgres": "/var/lib/postgresql",
                    "opensearch": "/usr/share/opensearch/data",
                    "vespa": "/opt/vespa/var",
                }[engine],
                stop,
            )
            try:
                subprocess.run(args, env=env, check=True)
                if not cid:
                    started = time.monotonic()
                    subprocess.run(
                        [client, "-B", HERE / "lifecycle.py", out, endpoint],
                        env=env,
                        check=True,
                    )
                    recovery = json.loads((out / "recovery.json").read_text())
                    recovery["verified_s"] = time.monotonic() - started
                    publish(out / "recovery.json", recovery)
            finally:
                stop.set()
        after = allocated(engine, cid, endpoint, antfly="/antflydb")
        publish(
            out / "storage.json",
            dict(before_bytes=before, after_restart_bytes=after, **job.result()),
        )
        publish(
            out / "deployment.json", dict(engine=engine, image=image if cid else None)
        )
        success = True
    finally:
        if cid:
            docker("stop", "-t", "90", cid)
            if success:
                docker("rm", "-v", cid)
            else:
                publish(root / (engine + "-retained.json"), dict(id=cid))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("corpus", "workload", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument(
        "--engines",
        nargs="+",
        choices=["postgres", "antfly", "lance", "vespa", "opensearch"],
        required=True,
    )
    parser.add_argument("--lance-python")
    parser.add_argument("--antfly-image")
    parser.add_argument("--free-gib", type=int, default=24)
    opts = parser.parse_args()
    if "antfly" in opts.engines and not re.fullmatch(
        "ghcr.io/antflydb/antfly@sha256:[a-f0-9]{64}", opts.antfly_image or ""
    ):
        parser.error("pin the Antfly release digest")
    for engine in opts.engines:
        run(engine, opts)


if __name__ == "__main__":
    main()
