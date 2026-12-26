"""Run the full frozen passage comparison twice in reverse order on one Docker VM."""

import argparse
import hashlib
import http.client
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

from dataset import sha256_file
from engines import call
from native_documents import publish
from qualify import PG
from trial_storage import allocated, monitor

HERE = Path(__file__).resolve().parent


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *args], text=True, **kwargs).strip()


FINGERPRINT = "a42e9bdaba4fcbdeb52950b0bc1868e9f9ef6ad4b1b6876929802ba341563105"


def verify_inputs(corpus, workload):
    manifest = json.loads((corpus / "manifest.json").read_text())
    receipts = sorted((corpus / "receipts").glob("*.json"))
    fingerprint = hashlib.sha256()
    for path in [corpus / "manifest.json", corpus / "queries.json", *receipts]:
        fingerprint.update(bytes.fromhex(sha256_file(path)))
    if fingerprint.hexdigest() != FINGERPRINT:
        raise ValueError("unrecognized full OfficeQA corpus")
    for name, expected in manifest["workload_sha256"].items():
        if sha256_file(workload / name) != expected:
            raise ValueError("workload changed")
    for g in ("a", "b"):
        root = corpus / g
        if (root / "chunks.jsonl").exists() or {
            p.stem for p in (root / "documents").glob("*.jsonl")
        } != {p.stem for p in receipts}:
            raise ValueError("unexpected generation inventory")
        for receipt in receipts:
            shard = root / "documents" / (receipt.stem + ".jsonl")
            if sha256_file(shard) != json.loads(receipt.read_text())["sha256"][g]:
                raise ValueError("vector shard changed")


def check_cap(lines, device, rate):
    matching = [
        row.split()[1:]
        for row in lines.splitlines()
        if row.split() and row.split()[0] == device
    ]
    if len(matching) != 1 or f"riops={rate}" not in matching[0]:
        raise RuntimeError("unverified database read cap")


def dense_candidate_settings():
    """Use the retained test's posting treatment with the full trial's tracing."""
    from retained_posting_ab import MEMORY_ARMS

    return {
        **{
            "ANTFLY_EXPERIMENT_" + k: v
            for k, v in MEMORY_ARMS["expanded64-posting"].items()
        },
        "ANTFLY_EXPERIMENT_DENSE_REPLAY_SUBTREES": 1,
        "ANTFLY_BENCH_HBC_WRITE_PROFILE": 1,
        "ANTFLY_BENCH_MEMORY_ATTRIBUTION": 1,
        "ANTFLY_BENCH_MEMORY_ATTRIBUTION_EVERY": 128,
    }


SCRATCH_SWITCHES = (
    "phase_scratch",
    "construction_scratch",
    "checkpoint_scratch",
    "query_scratch",
    "file_pressure",
    "io_pressure",
    "flex_replay",
    "transient_admission",
    "owner_slabs",
    "ordinal_first_fill",
    "ordinal_scope",
)


def memory_settings(args):
    if getattr(args, "first_dense_profile", False) and not getattr(
        args, "serving_memory", False
    ):
        raise ValueError("first-pass profiles require serving memory diagnostics")
    extra = {
        "ANTFLY_EXPERIMENT_" + k.upper(): 1
        for k in SCRATCH_SWITCHES
        if getattr(args, k, False)
    }
    if extra and getattr(args, "retained_memory_screen", False):
        raise ValueError("do not change the retained screen control")
    if getattr(args, "phase_scratch", False) and any(
        getattr(args, k, False) for k in SCRATCH_SWITCHES[1:4]
    ):
        raise ValueError("choose phase scratch or individual scratch settings")
    if getattr(args, "flex_replay", False) and not (
        getattr(args, "phase_scratch", False)
        or getattr(args, "construction_scratch", False)
    ):
        raise ValueError("adaptive replay windows require construction scratch")
    if getattr(args, "owner_allocations", False):
        extra["ANTFLY_BENCH_OWNER_ALLOCATIONS"] = 1
    if getattr(args, "rss_trim", False):
        extra["ANTFLY_EXPERIMENT_RSS_TRIM"] = 1
    mib = getattr(args, "ordinal_map_mib", None)
    if mib is not None:
        if not 0 <= mib <= 4096:
            raise ValueError("ordinal map budget out of range")
        extra["ANTFLY_DENSE_ORDINAL_MAP_MIB"] = mib
    if getattr(args, "candidate_timing", False):
        if (
            not getattr(args, "antfly_dense_candidate", False)
            or getattr(args, "owner_allocations", False)
            or getattr(args, "fixed_memory_passes", 0)
            or getattr(args, "serving_memory", False)
            or getattr(args, "memory_timeline", False)
            or getattr(args, "postcutover_effort", False)
        ):
            raise ValueError("candidate timing requires an isolated uninstrumented run")
    elif (extra or getattr(args, "fixed_memory_passes", 0)) and not getattr(
        args, "serving_memory", False
    ):
        raise ValueError("extra diagnostics require serving memory")
    return extra


ORDINAL_TIMING = {
    "shipping": (),
    "expanded-fill": ("EXPAND", "FIRST_FILL"),
    "interleaved": ("EXPAND", "FIRST_FILL", "INTERLEAVED"),
    "prefix": ("EXPAND", "FIRST_FILL", "WINDOW_PREFIX"),
}


def ordinal_settings(name):
    if name not in ORDINAL_TIMING:
        raise ValueError("unsupported ordinal arm")
    return {"ANTFLY_EXPERIMENT_ORDINAL_" + k: 1 for k in ORDINAL_TIMING[name]}


def candidate_settings(args):
    extra = memory_settings(args)
    arm = getattr(args, "ordinal_timing", None)
    if getattr(args, "idle_after_timing", False) and (
        arm != "shipping" or getattr(args, "ordinal_study", False)
    ):
        raise ValueError("idle diagnostics require a separate shipping trial")
    if getattr(args, "ordinal_study", False) and arm not in (
        "expanded-fill",
        "shipping",
    ):
        raise ValueError("the reader study requires a shipping or expanded-fill parent")
    if arm is not None:
        if (
            not getattr(args, "candidate_timing", False)
            or getattr(args, "base_timing", False)
            or getattr(args, "verify_ordinal_control", False)
            or extra
        ):
            raise ValueError("ordinal timing requires an isolated candidate")
        # No shifts to LSM, posting, or ordinal budgets in this comparison.
        return ordinal_settings(arm)
    if getattr(args, "base_timing", False):
        if (
            not getattr(args, "candidate_timing", False)
            or extra
            or getattr(args, "verify_ordinal_control", False)
            or getattr(args, "first_dense_profile", False)
        ):
            raise ValueError("base timing requires a clean uninstrumented candidate")
        return {}
    settings = dense_candidate_settings() if args.antfly_dense_candidate else {}
    if getattr(args, "candidate_timing", False):
        settings = {
            k: v for k, v in settings.items() if not k.startswith("ANTFLY_BENCH_")
        }
    return settings | extra


def candidate_image(image):
    """Accept only an existing immutable local test image, never a moving tag."""
    if not image or not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("candidate requires a full local Docker image ID")
    if docker("image", "inspect", "-f", "{{.Id}}", image) != image:
        raise RuntimeError("candidate image mismatch")
    return image


def verify_candidate(container, image, settings):
    if docker("inspect", "-f", "{{.Image}}", container) != image:
        raise RuntimeError("running image differs from the candidate")
    for key, value in settings.items():
        if docker("exec", container, "printenv", key) != str(value):
            raise RuntimeError("unexpected candidate setting " + key)


def monitor_residency(container, stop, path, serving=False):
    keys = ("anon", "file", "pgmajfault", "workingset_refault_file")
    next_probe = 0
    ranks = path.parent / "rankings"
    with path.open("x") as out:
        while not stop.wait(20):
            try:
                raw = subprocess.check_output(
                    ["docker", "exec", container, "cat", "/sys/fs/cgroup/memory.stat"],
                    timeout=8,
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                counters = dict(line.split() for line in raw.splitlines())
                sample = {key: int(counters[key]) for key in keys}
            except (subprocess.SubprocessError, OSError, KeyError, ValueError):
                continue  # A restart can interrupt a sample. The report checks coverage.
            print(json.dumps(dict(t=int(time.time()), **sample)), file=out, flush=True)
            # Keep the writer and the scheduled client independent of scrapes.
            # Do not poll the metrics endpoint during the scored passes.
            progress = ranks / "b-write-progress.json"
            if (
                serving
                and time.monotonic() >= next_probe
                and progress.is_file()
                and not (ranks / "cutover-measurements.json").exists()
            ):
                import serving_memory

                next_probe = time.monotonic() + 60
                try:
                    rows = json.loads(progress.read_text())["acknowledged_rows"]
                    point = dict(rows=rows, **serving_memory.sample(container))
                except (
                    subprocess.SubprocessError,
                    OSError,
                    http.client.HTTPException,
                    KeyError,
                    ValueError,
                ):
                    point = dict(unavailable=True)
                with (path.parent / "ingest-memory.jsonl").open("a") as probes:
                    print(json.dumps(point), file=probes)


def run(args):
    candidate = getattr(args, "antfly_dense_candidate", False)
    serving = getattr(args, "serving_memory", False)
    if serving and (not candidate or not args.memory_timeline):
        raise ValueError(
            "serving memory requires the dense candidate and memory timeline"
        )
    if candidate and (
        args.engine != "antfly" or args.pilot or args.antfly_tenant_tables
    ):
        raise ValueError("candidate requires a full Antfly trial with a shared index")
    settings = candidate_settings(args)
    timing = getattr(args, "candidate_timing", False)
    arm = getattr(args, "ordinal_timing", None)
    study = getattr(args, "ordinal_study", False)
    idle = getattr(args, "idle_after_timing", False)
    control = getattr(args, "verify_ordinal_control", False)
    if control and not timing:
        raise ValueError("ordinal control follows a full candidate timing run")
    screen = getattr(args, "retained_memory_screen", False)
    if screen and not serving:
        raise ValueError("retained screen requires a serving memory trial")
    fixed = getattr(args, "fixed_memory_passes", 0)
    guest = json.loads(docker("info", "--format", "{{json .}}"))
    if (
        guest["OSType"] != "linux"
        or guest["NCPU"] != 4
        or not 7 * 2**30 < guest["MemTotal"] <= 8 * 2**30
    ):
        raise ValueError("expected a four-vCPU, eight-GiB Linux guest")
    if docker("ps", "-q"):
        raise RuntimeError("benchmark guest already has running containers")
    verify_inputs(args.corpus, args.workload)
    if docker("ps", "-q"):
        raise RuntimeError("guest became busy during verification")
    order = (
        (args.engine,) if args.engine else ("antfly", "postgres", "postgres", "antfly")
    )
    images = {}
    for engine, image in (("antfly", args.antfly_image), ("postgres", PG)):
        if engine not in order:
            continue
        if candidate:
            images[engine] = candidate_image(image)
            continue
        subprocess.run(["docker", "pull", image], check=True)
        info = json.loads(docker("image", "inspect", image))[0]
        digest = image.split("@")[-1] if "@" in image else None
        candidates = [
            item
            for item in info["RepoDigests"]
            if digest is None or item.endswith("@" + digest)
        ]
        if not candidates:
            raise RuntimeError("pulled image differs from requested digest")
        images[engine] = candidates[0]

    publish(
        args.out / "protocol.json",
        {
            "order": order,
            "pilot": args.pilot,
            "postgres_layout": args.pg_layout,
            "antfly_b_layout": "tenant-tables"
            if getattr(args, "antfly_tenant_tables", False)
            else "shared",
            "read_iops": args.read_iops,
            "device": args.device,
            "prepared_sha256": FINGERPRINT,
            "images": images,
            **({"measurement_settings": settings} if candidate else {}),
            **({"serving_memory": True} if serving else {}),
            **(
                {"first_dense_profile": True}
                if getattr(args, "first_dense_profile", False)
                else {}
            ),
            **({"candidate_timing": True} if timing else {}),
            **({"ordinal_timing": arm} if arm else {}),
            **({"ordinal_study": True} if study else {}),
            **({"idle_after_timing": True} if idle else {}),
            **({"base_timing": True} if getattr(args, "base_timing", False) else {}),
            **({"verify_ordinal_control": True} if control else {}),
            **({"retained_memory_screen": True} if screen else {}),
            **({"fixed_memory_passes": fixed} if fixed else {}),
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
        if docker("ps", "-q"):
            raise RuntimeError("benchmark guest already has running containers")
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
            "--label",
            "officeqa.matched=1",
            "--device-read-iops",
            f"{args.device}:{args.read_iops}",
            "--ulimit",
            "nofile=65536:65536",
            "-p",
            f"127.0.0.1::{port}",
        ]
        if engine == "antfly":
            cmd += [
                *(["-p", "127.0.0.1::4200"] if serving else []),
                "--mount",
                "type=volume,destination=/antflydb",
                "-e",
                "ANTFLY_BOOTSTRAP_ADMIN_PASSWORD",
                *[part for k, v in settings.items() for part in ("-e", f"{k}={v}")],
                images[engine],
                "standalone",
                "--host",
                "0.0.0.0",
                "--port",
                str(port),
                "--auth",
                "true",
                "--health",
                "true" if serving else "false",
                *(["--health-port", "4200"] if serving else []),
                "--data-dir",
                "/antflydb",
            ]
        else:
            cmd += [
                "--shm-size",
                "2g",
                "--mount",
                "type=volume,destination=/var/lib/postgresql",
                "-e",
                "POSTGRES_PASSWORD",
                images[engine],
                "-c",
                "shared_buffers=1GB",
                "-c",
                "maintenance_work_mem=1GB",
            ]
        container = docker(*cmd, env=env)
        complete = False
        try:
            if candidate:
                verify_candidate(container, images[engine], settings)
                publish(folder / "applied.json", settings)
            mount = "/antflydb" if engine == "antfly" else "/var/lib/postgresql"
            mounts = docker("exec", container, "cat", "/proc/self/mountinfo")
            (device,) = [
                line.split()[2]
                for line in mounts.splitlines()
                if line.split()[4] == mount
            ]
            cap = docker("exec", container, "cat", "/sys/fs/cgroup/io.max")
            # A volume can live on vdb1 while the controller limits its parent vdb.
            capped = device
            if not any(line.startswith(device + " ") for line in cap.splitlines()):
                if not docker(
                    "exec", container, "cat", f"/sys/dev/block/{device}/partition"
                ).isdigit():
                    raise RuntimeError("expected a guest disk partition")
                capped = docker(
                    "exec", container, "cat", f"/sys/dev/block/{device}/../dev"
                )
            check_cap(cap, capped, args.read_iops)
            publish(
                folder / "device.json",
                {"device": device, "capped_device": capped, "cap": cap},
            )
            free = (
                int(
                    docker("exec", container, "df", "-Pk", mount)
                    .splitlines()[-1]
                    .split()[3]
                )
                * 1024
            )
            host_free = shutil.disk_usage(Path.home()).free
            publish(folder / "space.json", {"guest_free": free, "home_free": host_free})
            # Reserve space for the new generation and the VM's free-space floor.
            if min(free, host_free) < (24 if args.pilot else 64) * 2**30:
                raise RuntimeError("insufficient headroom on VM or host")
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
                "--restart-container",
                container,
                "--readiness-probe-ordinal",
                "284",
            ]
            if engine == "antfly":
                client += ["--access", "api_key"]
                if serving:
                    client.append("--serving-memory")
                    if getattr(args, "first_dense_profile", False):
                        client.append("--first-dense-profile")
                if timing:
                    client.append("--repeat-default")
                if arm:
                    client.append("--phase-io")
                if fixed:
                    client.extend(["--fixed-memory-passes", str(fixed)])
                if args.postcutover_effort:
                    client.append("--postcutover-effort")
                if args.antfly_tenant_tables:
                    client.append("--antfly-tenant-tables")
            else:
                client += ["--pg-layout", args.pg_layout]
            if args.pilot:
                client += ["--passage-pilot"]
            before = allocated(engine, container, antfly=mount)
            stop = Event()
            with (
                ThreadPoolExecutor(2) as pool,
                (folder / "client.log").open("wb") as log,
            ):
                samples = pool.submit(monitor, container, mount, stop)
                resident = None
                try:
                    if getattr(args, "memory_timeline", False):
                        resident = pool.submit(
                            monitor_residency,
                            container,
                            stop,
                            folder / "resident.jsonl",
                            serving,
                        )
                    code = subprocess.run(
                        client, env=env, stdout=log, stderr=subprocess.STDOUT
                    ).returncode
                finally:
                    stop.set()
            if resident is not None:
                resident.result()
            publish(
                folder / "storage.json",
                dict(
                    before_bytes=before,
                    after_restart_bytes=allocated(engine, container, antfly=mount)
                    if code == 0
                    else None,
                    **samples.result(),
                ),
            )
            receipt = (
                folder / "rankings" / ("pilot.json" if args.pilot else "result.json")
            )
            publish(
                folder / "exit.json",
                {"code": code, "terminal_receipt": receipt.is_file()},
            )
            if serving:
                from serving_memory import collect_batch_counters

                publish(folder / "batch-memory.json", collect_batch_counters(container))
            complete = code == 0 and receipt.is_file()
            if complete and arm:
                from matched_passage_report import summarize

                # Keep a failed database for diagnosis even when the client
                # exited normally but a recovered pass changed a ranking.
                complete = False
                complete = summarize(args.out)["trials"][0][
                    "serving_and_restart_passed"
                ]
            if not complete:
                raise RuntimeError(
                    f"{engine} failed qualification, inspect private receipts"
                )
        finally:
            with (folder / "server.log").open("wb") as log:
                subprocess.run(
                    ["docker", "logs", "--tail", "2000", container],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            docker("stop", "-t", "90" if control or arm else "30", container)
            if (
                complete
                and arm
                and docker("inspect", "-f", "{{.State.ExitCode}}", container) != "0"
            ):
                publish(folder / "retained-container.json", {"id": container})
                raise RuntimeError("unclean timing shutdown")
            if complete and (control or study or idle):
                # No further timing samples. A failed comparison leaves the
                # stopped parent and its volume available for diagnosis.
                try:
                    script = "ordinal_control"
                    if study:
                        script = "ordinal_study"
                    if idle:
                        script = "idle_after_timing"
                    with (folder / (script.replace("_", "-") + ".log")).open(
                        "xb"
                    ) as log:
                        subprocess.run(
                            [
                                sys.executable,
                                "-u",
                                HERE / (script + ".py"),
                                container,
                                folder,
                                args.corpus,
                                args.workload,
                            ],
                            env=env,
                            stdout=log,
                            stderr=subprocess.STDOUT,
                            check=True,
                        )
                except BaseException:
                    publish(folder / "retained-container.json", {"id": container})
                    raise
            if complete and not screen:
                docker("rm", "-v", container)
            else:
                publish(folder / "retained-container.json", {"id": container})
        if screen:
            # Use only the new trial's credentials. The retained source is
            # stopped and the reader comparison creates a separate copy.
            with (folder / "screen.log").open("xb") as log:
                subprocess.run(
                    [
                        sys.executable,
                        "-u",
                        HERE / "retained_memory_screen.py",
                        args.out,
                        args.corpus,
                        args.workload,
                    ],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    check=True,
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("corpus", "workload", "out"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--antfly-image")
    parser.add_argument(
        "--antfly-dense-candidate",
        action="store_true",
        help="Qualify expanded64-posting on a fresh volume with a local sha256 image ID",
    )
    parser.add_argument("--engine", choices=("postgres", "antfly"))
    parser.add_argument("--pilot", action="store_true")
    parser.add_argument(
        "--memory-timeline",
        action="store_true",
        help="Record cgroup memory counters every 20 seconds",
    )
    parser.add_argument("--antfly-tenant-tables", action="store_true")
    parser.add_argument(
        "--fixed-memory-passes", type=int, choices=range(1, 5), default=0
    )
    parser.add_argument("--owner-allocations", action="store_true")
    parser.add_argument(
        "--verify-ordinal-control",
        action="store_true",
        help="After timing and recovery, reopen the same disposable tree without ordinal caching and verify the 408 dense rankings",
    )
    parser.add_argument(
        "--retained-memory-screen",
        action="store_true",
        help="Keep a successful stopped memory trial and compare read settings on a disposable copy",
    )
    parser.add_argument(
        "--candidate-timing",
        action="store_true",
        help="Time the local candidate without benchmark flags, profiling or health polling",
    )
    parser.add_argument(
        "--base-timing",
        action="store_true",
        help="Use the pinned base image with no candidate switches during candidate timing",
    )
    parser.add_argument("--rss-trim", action="store_true")
    parser.add_argument(
        "--idle-after-timing",
        action="store_true",
        help="After clean shipping timing, isolate five minutes of maintenance on a separate reader",
    )
    parser.add_argument(
        "--ordinal-timing",
        choices=ORDINAL_TIMING,
        help="Compare only ordinal settings on the shipping configuration",
    )
    parser.add_argument(
        "--ordinal-study",
        action="store_true",
        help="Run mirrored same-tree reader trials after timing and recovery",
    )
    for flag in SCRATCH_SWITCHES:
        parser.add_argument("--" + flag.replace("_", "-"), action="store_true")
    parser.add_argument("--ordinal-map-mib", type=int)
    parser.add_argument(
        "--first-dense-profile",
        action="store_true",
        help="Profile the scored first dense pass in a memory diagnostic only",
    )
    parser.add_argument(
        "--serving-memory",
        action="store_true",
        help="Sample serving WAL, process and cache ownership during a full candidate trial and repeat dense search after recovery",
    )
    parser.add_argument(
        "--postcutover-effort",
        action="store_true",
        help="After the full Antfly receipt, run a separate warm search-effort diagnostic",
    )
    parser.add_argument(
        "--pg-layout", choices=("shared", "partitioned"), default="partitioned"
    )
    parser.add_argument("--device", default="/dev/vdb")
    parser.add_argument("--read-iops", type=int, default=6000)
    args = parser.parse_args()
    if (
        args.postcutover_effort or args.antfly_tenant_tables or args.memory_timeline
    ) and (args.pilot or args.engine != "antfly"):
        parser.error("Antfly diagnostics require --engine antfly and a full trial")
    if args.engine != "postgres" and not args.antfly_image:
        parser.error("Antfly requires --antfly-image")
    if args.pilot and not args.engine:
        parser.error("specify one pilot engine")
    os.umask(0o077)
    args.out.mkdir(parents=True, exist_ok=False)
    run(args)
