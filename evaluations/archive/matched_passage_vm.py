"""Run the full frozen passage comparison twice in reverse order on one Docker VM."""

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from engines import call
from native_documents import publish
from qualify import PG

HERE = Path(__file__).resolve().parent


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, **kwargs).strip()


def run(args):
    guest = json.loads(docker("info", "--format", "{{json .}}"))
    if (
        guest["OSType"] != "linux"
        or guest["NCPU"] != 4
        or not 7 * 2**30 < guest["MemTotal"] <= 8 * 2**30
    ):
        raise ValueError("expected a four-vCPU, eight-GiB Linux guest")
    if docker("ps", "-q"):
        raise RuntimeError("benchmark guest already has running containers")
    images = {}
    for engine, image in (("antfly", args.antfly_image), ("postgres", PG)):
        subprocess.run(["docker", "pull", image], check=True)
        info = json.loads(docker("image", "inspect", image))[0]
        images[engine] = info["RepoDigests"][0]
    order = ("antfly", "postgres", "postgres", "antfly")
    publish(
        args.out / "protocol.json",
        {
            "order": order,
            "images": images,
            "guest_cpus": guest["NCPU"],
            "guest_memory_bytes": guest["MemTotal"],
            "guest_kernel": guest["KernelVersion"],
            "corpus_manifest_sha256": hashlib.sha256(
                (args.corpus / "manifest.json").read_bytes()
            ).hexdigest(),
            "queries_sha256": hashlib.sha256(
                (args.corpus / "queries.json").read_bytes()
            ).hexdigest(),
            "probe": 284,
            "qps": 2,
            "max_inflight": 8,
        },
    )
    for number, engine in enumerate(order, 1):
        folder = args.out / f"{number}-{engine}"
        folder.mkdir()
        secret = secrets.token_urlsafe(32)
        env = dict(
            os.environ,
            POSTGRES_PASSWORD=secret,
            PGPASSWORD=secret,
            ANTFLY_BOOTSTRAP_ADMIN_PASSWORD=secret,
            ARCHIVE_ANTFLY_AUTH="admin:" + secret,
        )
        port = 8080 if engine == "antfly" else 5432
        cmd = [
            "run",
            "-d",
            "--ulimit",
            "nofile=65536:65536",
            "-p",
            f"127.0.0.1::{port}",
        ]
        if engine == "antfly":
            cmd += [
                "--mount",
                "type=volume,destination=/antflydb",
                "-e",
                "ANTFLY_BOOTSTRAP_ADMIN_PASSWORD",
                images[engine],
                "standalone",
                "--host",
                "0.0.0.0",
                "--port",
                str(port),
                "--auth",
                "true",
                "--health",
                "false",
                "--data-dir",
                "/antflydb",
            ]
        else:
            cmd += ["--shm-size", "1g", "-e", "POSTGRES_PASSWORD", images[engine]]
        container = docker(*cmd, env=env)
        complete = False
        try:
            host = docker("port", container, f"{port}/tcp").splitlines()[0]
            url = (
                "http://" + host
                if engine == "antfly"
                else "postgresql://postgres@" + host + "/postgres"
            )
            for _ in range(120):
                if docker("inspect", "-f", "{{.State.Running}}", container) != "true":
                    raise RuntimeError(f"{engine} exited before readiness")
                try:
                    if engine == "antfly":
                        call(
                            url + "/db/v1/tables",
                            "GET",
                            auth=env["ARCHIVE_ANTFLY_AUTH"],
                        )
                    else:
                        import psycopg

                        with psycopg.connect(
                            url, password=secret, connect_timeout=2
                        ) as conn:
                            conn.execute("SELECT 1")
                    break
                except Exception:
                    time.sleep(1)
            else:
                raise TimeoutError(engine)
            client = [
                sys.executable,
                "-u",
                HERE / "compare.py",
                engine,
                "--endpoint",
                url,
                "--corpus",
                args.corpus,
                "--workload",
                args.workload,
                "--out",
                folder / "rankings",
                "--readiness-probe-ordinal",
                "284",
            ]
            if engine == "antfly":
                client += ["--access", "api_key"]
            with (folder / "client.log").open("wb") as log:
                code = subprocess.run(
                    client, env=env, stdout=log, stderr=subprocess.STDOUT
                ).returncode
            complete = (folder / "rankings/result.json").is_file()
            publish(folder / "exit.json", {"code": code, "terminal_receipt": complete})
            if not complete:
                raise RuntimeError(f"{engine} produced no terminal receipt")
        finally:
            with (folder / "server.log").open("wb") as log:
                subprocess.run(
                    ["docker", "logs", "--tail", "2000", container],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            docker("stop", "-t", "30", container)
            if complete:
                docker("rm", "-v", container)
            else:
                publish(folder / "retained-container.json", {"id": container})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("corpus", "workload", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--antfly-image", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    args.out.mkdir(parents=True, exist_ok=False)
    run(args)
