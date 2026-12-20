"""Score the frozen passage index with tenant-specific PostgreSQL table grants."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import secrets
import time
from pathlib import Path

import psycopg
from dataset import sha256_file
from engines import Pg
from evidence import score_pages
from native_documents import publish
from psycopg import sql
from psycopg.types.json import Jsonb

TENANTS = ("public", "archive", "audit")


class BulkPg(Pg):
    def insert(self, rows):
        with self.writer.cursor().copy(
            f"COPY {self.name} (id,tenant,page,body,vec,metadata) FROM STDIN"
        ) as output:
            for row in rows:
                fields = {
                    k: row[k]
                    for k in ("collection_code", "review_band", "retention_years")
                    if k in row
                }
                output.write_row(
                    (
                        row["id"],
                        row["tenant"],
                        row["page"],
                        row["body"],
                        str(row["vec"]),
                        Jsonb(fields),
                    )
                )


class PartitionedPg(BulkPg):
    def read_table(self, tenant):
        if tenant not in TENANTS:
            raise ValueError("unknown tenant")
        return f"{self.name}_{tenant}"

    def prepare_partitions(self, args, manifest, fingerprint):
        from compare import load

        db = self.writer
        with db.transaction():
            # Bind persistent setup to this exact frozen corpus. A failed setup
            # rolls back tables, indexes, roles and the marker together.
            if db.execute("SELECT to_regclass(%s)", (self.name,)).fetchone()[0]:
                saved = db.execute(
                    "SELECT obj_description(to_regclass(%s),'pg_class')", (self.name,)
                ).fetchone()[0]
                if saved != fingerprint:
                    raise ValueError("existing partition set belongs to another corpus")
            else:
                db.execute("CREATE EXTENSION IF NOT EXISTS vector")
                db.execute(f"""CREATE TABLE {self.name}(
                    id text NOT NULL, tenant text NOT NULL, page text NOT NULL,
                    body text NOT NULL, metadata jsonb NOT NULL, vec vector(768) NOT NULL,
                    lex tsvector GENERATED ALWAYS AS (to_tsvector('english',body)) STORED
                ) PARTITION BY LIST(tenant)""")
                for tenant in TENANTS:
                    leaf = self.read_table(tenant)
                    db.execute(
                        f"CREATE TABLE {leaf} PARTITION OF {self.name} FOR VALUES IN ('{tenant}')"
                    )
                    db.execute(f"CREATE ROLE {leaf}_reader LOGIN")
                    db.execute(f"GRANT SELECT ON {leaf} TO {leaf}_reader")
                count = load(self, args.corpus / "b", "b", True, batch_size=2048)
                if count != manifest["counts"]["b_rows"]:
                    raise ValueError("passage count differs from frozen corpus")
                db.execute(f"ALTER TABLE {self.name} ADD PRIMARY KEY (tenant,id)")
                db.execute(f"CREATE INDEX ON {self.name} USING gin(lex)")
                db.execute(
                    f"CREATE INDEX ON {self.name} USING hnsw(vec vector_cosine_ops)"
                )
                for field in ("collection_code", "review_band", "retention_years"):
                    db.execute(f"CREATE INDEX ON {self.name} ((metadata -> '{field}'))")
                db.execute(f"ANALYZE {self.name}")
                db.execute(
                    sql.SQL("COMMENT ON TABLE {} IS {}").format(
                        sql.Identifier(self.name), sql.Literal(fingerprint)
                    )
                )
        if self.indexed_counts()["rows"] != manifest["counts"]["b_rows"]:
            raise ValueError("stored passage count differs from frozen inventory")
        for tenant in TENANTS:
            leaf = self.read_table(tenant)
            role = leaf + "_reader"
            password = secrets.token_hex(24)
            db.execute(
                sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                    sql.Identifier(role), sql.Literal(password)
                )
            )
            pool = self.open_reader_pool(tenant, role, password)
            with pool.connection() as reader:
                for table in [
                    self.name,
                    *(self.read_table(t) for t in TENANTS if t != tenant),
                ]:
                    try:
                        reader.execute(f"SELECT 1 FROM {table} LIMIT 0")
                    except psycopg.errors.InsufficientPrivilege:
                        continue
                    raise ValueError("reader can access parent or sibling")
                reader.execute(f"SELECT 1 FROM {leaf} LIMIT 0")


class MigrationPg(BulkPg):
    """Load into a new generation, then build all search indexes before cutover."""

    def __init__(self, url, name, *, partitioned):
        super().__init__(url, name)
        self.partitioned = partitioned
        self.match_any_lexeme = True

    def create(self, dim):
        db = self.writer
        db.execute("CREATE EXTENSION IF NOT EXISTS vector")
        partition = " PARTITION BY LIST(tenant)" if self.partitioned else ""
        db.execute(f"""CREATE TABLE {self.name}(
            id text NOT NULL, tenant text NOT NULL, page text NOT NULL,
            body text NOT NULL, metadata jsonb NOT NULL, vec vector({int(dim)}) NOT NULL,
            lex tsvector GENERATED ALWAYS AS (to_tsvector('english',body)) STORED,
            PRIMARY KEY(tenant,id)){partition}""")
        if self.partitioned:
            for tenant in TENANTS:
                db.execute(
                    f"CREATE TABLE {self.name}_{tenant} PARTITION OF {self.name} FOR VALUES IN ('{tenant}')"
                )
        # Only grant access through the parent so the same RLS policies apply
        # and each role's constant tenant predicate can prune partitions.
        db.execute(f"ALTER TABLE {self.name} ENABLE ROW LEVEL SECURITY")
        self.create_readers()

    def evolve(self):
        # Both generations already carry the evolved metadata.
        pass

    def finish(self):
        db = self.writer
        db.execute(f"CREATE INDEX ON {self.name} USING gin(lex)")
        db.execute(f"CREATE INDEX ON {self.name} USING hnsw(vec vector_cosine_ops)")
        for field in ("collection_code", "review_band", "retention_years"):
            db.execute(f"CREATE INDEX ON {self.name} (tenant,(metadata -> '{field}'))")
        super().finish()


def run(args):
    from compare import observations

    manifest = json.loads((args.corpus / "manifest.json").read_text())
    provenance = json.loads((args.workload / "provenance.json").read_text())
    if (
        provenance["acquisition_sha256"] != manifest["acquisition_sha256"]
        or manifest["dimensions"] != 768
    ):
        raise ValueError("workload or dimensionality differs")
    for name, digest in manifest["workload_sha256"].items():
        if sha256_file(args.workload / name) != digest:
            raise ValueError("frozen workload changed")
    query_file = args.corpus / "queries.json"
    fingerprint = hashlib.sha256()
    for path in (args.corpus / "manifest.json", query_file):
        fingerprint.update(bytes.fromhex(sha256_file(path)))
    receipts = sorted((args.corpus / "receipts").glob("*.json"))
    shards = args.corpus / "b/documents"
    if (
        len(receipts) != manifest["counts"]["documents"]
        or {p.stem for p in receipts} != {p.stem for p in shards.glob("*.jsonl")}
        or (args.corpus / "b/chunks.jsonl").exists()
    ):
        raise ValueError("unexpected passage shard inventory")
    for path in receipts:
        digest = sha256_file(shards / (path.stem + ".jsonl"))
        if digest != json.loads(path.read_text())["sha256"]["b"]:
            raise ValueError("changed passage shard")
        fingerprint.update(bytes.fromhex(digest))
    identity = fingerprint.hexdigest()
    name = "part" + identity[:16]
    spec = {
        "scope": "partitioned-passage-serving",
        "source_sha256": identity,
        "k": 20,
        "depth": 100,
    }
    marker = args.out / "protocol.json"
    if marker.exists() and json.loads(marker.read_text()) != spec:
        raise ValueError("output belongs to another experiment")
    publish(marker, spec)
    pg = PartitionedPg(args.endpoint, name, reader_pool_size=1)
    try:
        pg.prepare_partitions(args, manifest, identity)
        queries = json.loads(query_file.read_text())
        gold = json.loads((args.workload / "judgments.json").read_text())
        if (
            len({q["id"] for q in queries}) != len(queries)
            or {q["id"] for q in queries if q["phase"] != "original"} != gold.keys()
        ):
            raise ValueError("queries and judgments differ")
        scores = {}
        for phase in ("after-schema-change", "original"):
            selected = [q for q in queries if q["phase"] == phase]
            if not selected:
                raise ValueError("missing frozen query set")
            for mode in ("lexical", "dense", "hybrid"):
                label = f"b-{phase}-{mode}"
                checkpoints = args.out / "queries" / label
                checkpoints.mkdir(parents=True, exist_ok=True)
                rankings, times = {}, []
                for i, q in enumerate(selected):
                    path = checkpoints / f"{i}.json"
                    if not path.exists():
                        eligible = (
                            set(gold[q["id"]]["eligible"])
                            if phase != "original"
                            else None
                        )
                        start = time.monotonic()
                        hits = observations(
                            pg, q, "b", mode, spec["depth"], spec["k"], eligible
                        )
                        elapsed = time.monotonic() - start
                        publish(
                            path, {"id": q["id"], "pages": hits, "seconds": elapsed}
                        )
                    result = json.loads(path.read_text())
                    if result["id"] != q["id"]:
                        raise ValueError("query checkpoint mismatch")
                    rankings[q["id"]] = result["pages"]
                    times.append(result["seconds"])
                publish(args.out / (label + ".json"), rankings)
                scores[label] = {
                    "queries": len(times),
                    "p95_seconds": sorted(times)[math.ceil(0.95 * len(times)) - 1],
                }
                if phase != "original":
                    scores[label]["quality"] = score_pages(
                        {q["id"]: gold[q["id"]] for q in selected}, rankings, spec["k"]
                    )
                print(f"completed {label}: {len(times)} queries", flush=True)
        publish(
            args.out / "result.json",
            spec
            | {
                "engine": "postgres",
                "source": manifest,
                "b_rows": manifest["counts"]["b_rows"],
                "results": scores,
                "isolation": "per-tenant partition SELECT grants, parent and sibling access denied",
            },
        )
    finally:
        pg.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("corpus", "workload", "out"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument(
        "--endpoint", required=True, help="owner DSN for a dedicated benchmark database"
    )
    args = parser.parse_args()
    os.umask(0o077)
    args.out.mkdir(parents=True, exist_ok=True)
    with (args.out / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args)
