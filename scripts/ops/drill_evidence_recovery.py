#!/usr/bin/env python3
"""Rehearse recovery of one evidence reference across four disposable stores."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import quote
from uuid import uuid4

from drill_postgres_recovery import INTEGRATION, private_file, run, sha256
from drill_postgres_recovery import drill as drill_postgres

EVIDENCE_ID = "recovery-evidence"
COLLECTION = "governed_evidence_recovery_drill"
POINT_ID = "81818181-0000-4000-8000-000000000004"
PRESERVED_POINT_ID = "81818181-0000-4000-8000-000000000005"
ERASED_SUBJECT_DIGEST = "a" * 64
PRESERVED_SUBJECT_DIGEST = "b" * 64


def require(actual, expected, description: str) -> None:
    if actual != expected:
        raise RuntimeError(f"{description}: expected {expected!r}, got {actual!r}")


def qdrant_json(port: int, method: str, path: str, body=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=20)) as connection:
        connection.request(
            method,
            path,
            json.dumps(body) if body is not None else None,
            {"Content-Type": "application/json"},
        )
        return qdrant_result(connection)


def qdrant_result(connection: HTTPConnection):
    with connection.getresponse() as response:
        if response.status != 200:
            raise RuntimeError(f"Qdrant request failed with HTTP {response.status}")
        body = json.loads(response.read(1024**2))
        require(body["status"], "ok", "Qdrant operation status")
        return body["result"]


def qdrant_restore(source: int, target: int, archive: Path) -> dict:
    collection = f"/collections/{COLLECTION}"
    erased_payload = {
        "evidence_id": EVIDENCE_ID,
        "tenant_id": "recovery-tenant",
        "source_version": "1",
        "subject_digest": ERASED_SUBJECT_DIGEST,
    }
    preserved_payload = {
        "evidence_id": "preserved-recovery-evidence",
        "tenant_id": "recovery-tenant",
        "source_version": "1",
        "subject_digest": PRESERVED_SUBJECT_DIGEST,
    }
    require(
        qdrant_json(target, "GET", "/collections")["collections"], [], "Qdrant target collections"
    )
    qdrant_json(
        source, "PUT", collection, {"vectors": {"passage_dense": {"size": 3, "distance": "Cosine"}}}
    )
    qdrant_json(
        source,
        "PUT",
        f"{collection}/points?wait=true",
        {
            "points": [
                {
                    "id": POINT_ID,
                    "vector": {"passage_dense": [1, 0, 0]},
                    "payload": erased_payload,
                },
                {
                    "id": PRESERVED_POINT_ID,
                    "vector": {"passage_dense": [0, 1, 0]},
                    "payload": preserved_payload,
                },
            ],
        },
    )
    snapshot = qdrant_json(source, "POST", f"{collection}/snapshots?wait=true")
    name = quote(snapshot["name"], safe="")
    with closing(HTTPConnection("127.0.0.1", source, timeout=20)) as connection:
        connection.request("GET", f"{collection}/snapshots/{name}")
        with connection.getresponse() as response, private_file(archive) as out:
            require(response.status, 200, "Qdrant snapshot download status")
            shutil.copyfileobj(response, out, 1024**2)
    checksum = sha256(archive)
    require(checksum, snapshot["checksum"], "Qdrant snapshot checksum")
    qdrant_json(source, "POST", f"{collection}/points/delete?wait=true", {"points": [POINT_ID]})
    require(
        qdrant_json(source, "POST", f"{collection}/points/count", {"exact": True})["count"],
        1,
        "Qdrant post-snapshot source erasure",
    )
    marker_path = archive.with_name(f"{archive.name}.erasure.json")
    with private_file(marker_path) as stream:
        stream.write(
            json.dumps(
                {"point_id": POINT_ID, "recorded_after_snapshot": True}, sort_keys=True
            ).encode()
        )

    started = monotonic()
    boundary = uuid4().hex
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="snapshot"; filename="{archive.name}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    tail = f"\r\n--{boundary}--\r\n".encode()
    with closing(HTTPConnection("127.0.0.1", target, timeout=30)) as connection:
        connection.putrequest("POST", f"{collection}/snapshots/upload?wait=true&priority=snapshot")
        connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        connection.putheader("Content-Length", str(len(head) + archive.stat().st_size + len(tail)))
        connection.endheaders()
        connection.send(head)
        with archive.open("rb") as stream:
            connection.send(stream)
        connection.send(tail)
        require(qdrant_result(connection), True, "Qdrant snapshot restore")
    count = qdrant_json(target, "POST", f"{collection}/points/count", {"exact": True})
    require(count["count"], 2, "Qdrant restored pre-erasure point count")
    stale_hit = qdrant_json(
        target,
        "POST",
        f"{collection}/points/query",
        {
            "query": [1, 0, 0],
            "using": "passage_dense",
            "with_payload": True,
            "limit": 1,
        },
    )["points"]
    require(
        [(hit["id"], hit["payload"]) for hit in stale_hit],
        [(POINT_ID, erased_payload)],
        "Qdrant restored the pre-erasure synthetic record before replay",
    )
    tombstone = json.loads(marker_path.read_text(encoding="utf-8"))
    if tombstone != {"point_id": POINT_ID, "recorded_after_snapshot": True}:
        raise RuntimeError("Qdrant erasure sidecar failed validation")
    qdrant_json(
        target,
        "POST",
        f"{collection}/points/delete?wait=true",
        {"points": [tombstone["point_id"]]},
    )
    count = qdrant_json(target, "POST", f"{collection}/points/count", {"exact": True})
    require(count["count"], 1, "Qdrant point count after erasure replay")
    hits = qdrant_json(
        target,
        "POST",
        f"{collection}/points/query",
        {
            "query": [0, 1, 0],
            "using": "passage_dense",
            "with_payload": True,
            "limit": 1,
        },
    )["points"]
    require(
        [(hit["id"], hit["payload"]) for hit in hits],
        [(PRESERVED_POINT_ID, preserved_payload)],
        "Qdrant replay preserved unrelated synthetic subject",
    )
    return {
        "artifact_sha256": checksum,
        "restore_and_verify_seconds": round(monotonic() - started, 3),
    }


def memgraph_restore(docker: str, source: str, start_target, archive: Path) -> dict:
    def query(container: str, cypher: str) -> list[list[str]]:
        result = run(
            docker,
            "exec",
            "-i",
            container,
            "mgconsole",
            "--output-format=csv",
            input=cypher + "\n",
            text=True,
            stdout=subprocess.PIPE,
        )
        rows = list(csv.reader(io.StringIO(result.stdout)))[1:]
        return [
            [json.loads(value) if value.startswith('"') else value for value in row] for row in rows
        ]

    nodes = "MATCH (n) RETURN count(n);"
    query(
        source,
        (
            "CREATE CONSTRAINT ON (e:RecoveryEvidence) ASSERT e.evidence_id IS UNIQUE;\n"
            f'CREATE (:RecoveryEvidence {{evidence_id: "{EVIDENCE_ID}", source_version: "1"}})'
            '-[:TEACHES]->(:Concept {name: "Reflection"});\n'
            f'CREATE (:RecoveryMemory {{subject_digest: "{ERASED_SUBJECT_DIGEST}", tenant_id: "recovery-tenant"}});\n'
            f'CREATE (:RecoveryMemory {{subject_digest: "{PRESERVED_SUBJECT_DIGEST}", tenant_id: "recovery-tenant"}});'
        ),
    )
    with private_file(archive) as stream:
        run(
            docker,
            "exec",
            "-i",
            source,
            "mgconsole",
            "--output-format=cypherl",
            input=b"DUMP DATABASE;\n",
            stdout=stream,
        )
    checksum = sha256(archive)
    marker_path = archive.with_name(f"{archive.name}.erasure.json")
    query(
        source,
        f'MATCH (m:RecoveryMemory {{subject_digest: "{ERASED_SUBJECT_DIGEST}"}}) DELETE m;',
    )
    require(
        query(
            source,
            f'MATCH (m:RecoveryMemory {{subject_digest: "{ERASED_SUBJECT_DIGEST}"}}) RETURN count(m);',
        ),
        [["0"]],
        "Memgraph post-snapshot source erasure",
    )
    with private_file(marker_path) as stream:
        stream.write(
            json.dumps(
                {
                    "subject_digest": ERASED_SUBJECT_DIGEST,
                    "tenant_id": "recovery-tenant",
                    "recorded_after_snapshot": True,
                },
                sort_keys=True,
            ).encode()
        )
    target = start_target()
    if target == source:
        raise RuntimeError("Memgraph recovery requires distinct fixture instances")
    require(query(target, nodes), [["0"]], "Memgraph target node count")
    started = monotonic()
    with archive.open("rb") as stream:
        run(
            docker,
            "exec",
            "-i",
            target,
            "mgconsole",
            "--output-format=csv",
            stdin=stream,
            stdout=subprocess.DEVNULL,
        )
    require(query(target, nodes), [["4"]], "Memgraph restored pre-erasure node count")
    require(
        query(target, "MATCH ()-[r]->() RETURN count(r);"), [["1"]], "Memgraph restored edge count"
    )
    require(
        query(
            target,
            (
                'MATCH (e:RecoveryEvidence)-[:TEACHES]->(:Concept {name: "Reflection"}) '
                "RETURN e.evidence_id, e.source_version;"
            ),
        ),
        [[EVIDENCE_ID, "1"]],
        "Memgraph restored traversal",
    )
    constraints = query(target, "SHOW CONSTRAINT INFO;")
    if not any(
        len(row) >= 3 and row[:2] == ["unique", "RecoveryEvidence"] and "evidence_id" in row[2]
        for row in constraints
    ):
        raise RuntimeError(f"Memgraph restored constraint missing: {constraints!r}")
    tombstone = json.loads(marker_path.read_text(encoding="utf-8"))
    if tombstone != {
        "recorded_after_snapshot": True,
        "subject_digest": ERASED_SUBJECT_DIGEST,
        "tenant_id": "recovery-tenant",
    }:
        raise RuntimeError("Memgraph erasure sidecar failed validation")
    query(
        target,
        f'MATCH (m:RecoveryMemory {{subject_digest: "{tombstone["subject_digest"]}"}}) DELETE m;',
    )
    require(
        query(
            target,
            f'MATCH (m:RecoveryMemory {{subject_digest: "{ERASED_SUBJECT_DIGEST}"}}) RETURN count(m);',
        ),
        [["0"]],
        "Memgraph erased subject after replay",
    )
    require(
        query(
            target,
            f'MATCH (m:RecoveryMemory {{subject_digest: "{PRESERVED_SUBJECT_DIGEST}"}}) RETURN count(m);',
        ),
        [["1"]],
        "Memgraph preserved unrelated synthetic subject",
    )
    return {
        "artifact_sha256": checksum,
        "restore_and_verify_seconds": round(monotonic() - started, 3),
    }


def redis_restore(docker: str, source: str, target: str, archive: Path) -> dict:
    def redis(container: str, *args: str) -> str:
        return run(
            docker,
            "exec",
            container,
            "redis-cli",
            "--raw",
            *args,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout.strip()

    require(redis(target, "DBSIZE"), "0", "Redis target key count")
    require(
        redis(source, "HSET", "job:recovery:meta", "evidence_id", EVIDENCE_ID, "status", "done"),
        "2",
        "Redis recovery job fields",
    )
    require(
        redis(source, "SET", "recovery:evidence", EVIDENCE_ID, "EX", "3600"),
        "OK",
        "Redis source cache entry",
    )
    require(
        redis(source, "SET", "recovery:other", "preserved-evidence", "EX", "3600"),
        "OK",
        "Redis unrelated synthetic cache entry",
    )
    require(redis(source, "SAVE"), "OK", "Redis source RDB")
    run(docker, "exec", source, "redis-check-rdb", "/data/dump.rdb", stdout=subprocess.DEVNULL)
    with private_file(archive) as stream:
        run(docker, "exec", source, "cat", "/data/dump.rdb", stdout=stream)
    checksum = sha256(archive)
    require(redis(source, "DEL", "recovery:evidence"), "1", "Redis post-snapshot source erasure")
    marker_path = archive.with_name(f"{archive.name}.erasure.json")
    with private_file(marker_path) as stream:
        stream.write(
            json.dumps(
                {"key": "recovery:evidence", "recorded_after_snapshot": True}, sort_keys=True
            ).encode()
        )
    started = monotonic()
    run(docker, "stop", target, stdout=subprocess.DEVNULL)
    run(docker, "cp", str(archive), f"{target}:/data/dump.rdb")
    run(docker, "start", target, stdout=subprocess.DEVNULL)
    deadline = monotonic() + 10
    while True:
        ready = subprocess.run(
            (docker, "exec", target, "redis-cli", "ping"),
            capture_output=True,
            timeout=3,
            check=False,
        )
        if ready.returncode == 0 and ready.stdout.strip() == b"PONG":
            break
        if monotonic() >= deadline:
            raise RuntimeError("Redis target did not answer after loading the RDB")
        sleep(0.25)
    require(redis(target, "DBSIZE"), "3", "Redis restored pre-erasure key count")
    require(
        redis(target, "GET", "recovery:evidence"),
        EVIDENCE_ID,
        "Redis restored the pre-erasure synthetic key before replay",
    )
    tombstone = json.loads(marker_path.read_text(encoding="utf-8"))
    if tombstone != {"key": "recovery:evidence", "recorded_after_snapshot": True}:
        raise RuntimeError("Redis erasure sidecar failed validation")
    require(redis(target, "DEL", tombstone["key"]), "1", "Redis replayed erasure tombstone")
    require(redis(target, "EXISTS", "recovery:evidence"), "0", "Redis erased key after replay")
    require(
        redis(target, "GET", "recovery:other"),
        "preserved-evidence",
        "Redis unrelated subject preserved",
    )
    require(
        redis(target, "HMGET", "job:recovery:meta", "evidence_id", "status"),
        f"{EVIDENCE_ID}\ndone",
        "Redis restored job metadata",
    )
    ttl = int(redis(target, "TTL", "recovery:other"))
    if not 0 < ttl <= 3600:
        raise RuntimeError(f"Redis recovered cache expiry is invalid: {ttl}")
    return {
        "artifact_sha256": checksum,
        "restore_and_verify_seconds": round(monotonic() - started, 3),
    }


def drill_projections(docker: str) -> dict:
    project = f"askmukthiguru-projection-recovery-{uuid4().hex}"
    compose = (
        docker,
        "compose",
        "--env-file",
        os.devnull,
        "-p",
        project,
        "-f",
        str(INTEGRATION / "compose.projection-recovery.yml"),
    )

    def endpoint(service: str):
        cid = run(*compose, "ps", "-q", service, stdout=subprocess.PIPE, text=True).stdout.strip()
        if not cid or len(cid.splitlines()) != 1:
            raise RuntimeError(f"Expected one container for {service}")
        (inspected,) = json.loads(run(docker, "inspect", cid, stdout=subprocess.PIPE).stdout)
        labels = inspected["Config"]["Labels"]
        require(labels.get("com.docker.compose.project"), project, "Projection recovery project")
        require(labels.get("com.docker.compose.service"), service, "Projection recovery service")
        if service.startswith("qdrant-"):
            (address,) = inspected["NetworkSettings"]["Ports"]["6333/tcp"]
            require(address["HostIp"], "127.0.0.1", "Qdrant fixture address")
            return int(address["HostPort"])
        expected_network = (
            f"{project}_graph-recovery" if service.startswith("memgraph-") else "none"
        )
        require(
            inspected["HostConfig"]["NetworkMode"], expected_network, "Projection fixture network"
        )
        if inspected["HostConfig"]["PortBindings"]:
            raise RuntimeError(f"Unexpected published port for {service}")
        return inspected["Id"]

    def start(*services: str) -> None:
        run(*compose, "up", "--wait", "--wait-timeout", "90", "--pull", "never", *services)

    def start_memgraph_target() -> str:
        run(*compose, "stop", "memgraph-source")
        start("memgraph-target")
        return endpoint("memgraph-target")

    try:
        stores = {}
        with tempfile.TemporaryDirectory(prefix="askmukthiguru-projection-recovery-") as tmp:
            for name, restore, archive in (
                ("qdrant", qdrant_restore, "collection.snapshot"),
                ("redis", redis_restore, "dump.rdb"),
            ):
                services = (f"{name}-source", f"{name}-target")
                start(*services)
                source, target = (endpoint(service) for service in services)
                if source == target:
                    raise RuntimeError(f"{name} recovery requires distinct fixture instances")
                args = () if name == "qdrant" else (docker,)
                stores[name] = restore(*args, source, target, Path(tmp) / archive)
                run(*compose, "stop", *services)
            start("memgraph-source")
            stores["memgraph"] = memgraph_restore(
                docker,
                endpoint("memgraph-source"),
                start_memgraph_target,
                Path(tmp) / "graph.cypher",
            )
        return stores
    finally:
        run(*compose, "down", "--volumes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker", default="docker", help="Docker executable")
    args = parser.parse_args()
    postgres = drill_postgres(args.docker)
    projections = drill_projections(args.docker)
    print(
        json.dumps(
            {
                "status": "PASS",
                "evidence_id": EVIDENCE_ID,
                "stores": {"postgres": postgres, **projections},
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
