#!/usr/bin/env python3
"""Verify logical PostgreSQL recovery between two freshly created fixture clusters."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from time import monotonic
from uuid import uuid4

INTEGRATION = Path(__file__).resolve().parents[2] / "backend/tests/integration"
PSQL = ("psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1", "-U", "postgres", "-d", "postgres")
EMPTY_TARGET = """
SELECT (
    (SELECT count(*) FROM pg_roles WHERE rolname !~ '^pg_') = 1
    AND EXISTS (SELECT FROM pg_roles WHERE rolname = 'postgres' AND rolsuper)
    AND (SELECT count(*) FROM pg_database WHERE NOT datistemplate) = 1
    AND NOT EXISTS (SELECT FROM pg_namespace WHERE nspname !~ '^pg_' AND nspname NOT IN
        ('information_schema', 'public'))
    AND NOT EXISTS (SELECT FROM pg_class WHERE relnamespace = 'public'::regnamespace)
    AND NOT EXISTS (SELECT FROM pg_proc WHERE pronamespace = 'public'::regnamespace)
)::text;
"""
EXPECTED = [
    "1",
    "1",
    "1",
    "recovery-evidence|Synthetic recovery passage.|2026-11-27T08:00:01Z",
    "3",
    "recovery_owner",
    "t|t|t",
    "0",
    "1",
]


def run(*command, **streams):
    return subprocess.run(command, check=True, timeout=180, **streams)


def private_file(path: Path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def drill(docker: str) -> dict:
    project = f"askmukthiguru-pg-recovery-{uuid4().hex}"
    compose = (
        docker,
        "compose",
        "--env-file",
        os.devnull,
        "-p",
        project,
        "-f",
        str(INTEGRATION / "compose.postgres-recovery.yml"),
    )

    def container(service: str) -> str:
        cid = run(*compose, "ps", "-q", service, stdout=subprocess.PIPE, text=True).stdout.strip()
        if not cid or len(cid.splitlines()) != 1:
            raise RuntimeError(f"Expected one container for {service}")
        (inspected,) = json.loads(run(docker, "inspect", cid, stdout=subprocess.PIPE).stdout)
        labels = inspected["Config"]["Labels"]
        if (
            labels.get("com.docker.compose.project") != project
            or labels.get("com.docker.compose.service") != service
            or inspected["HostConfig"]["NetworkMode"] != "none"
        ):
            raise RuntimeError(f"Target identity mismatch for {service}")
        return inspected["Id"]

    try:
        run(*compose, "up", "--wait", "--wait-timeout", "90", "--pull", "never")
        source, target = container("backup-source"), container("restore-target")
        if source == target:
            raise RuntimeError("Backup and restore require different PostgreSQL clusters")
        src = (docker, "exec", "-i", source)
        dst = (docker, "exec", "-i", target)
        with (INTEGRATION / "postgres_recovery_fixture.sql").open("rb") as fixture:
            run(*src, *PSQL, "--single-transaction", "-f", "-", stdin=fixture)
        verifier = run(
            *src,
            *PSQL,
            "-c",
            "SELECT rolpassword IS NOT NULL FROM pg_authid WHERE rolname = 'recovery_member';",
            stdout=subprocess.PIPE,
            text=True,
        )
        if verifier.stdout.strip() != "t":
            raise RuntimeError("Expected the source fixture to have a password verifier")
        empty = run(*dst, *PSQL, "-c", EMPTY_TARGET, stdout=subprocess.PIPE, text=True)
        if empty.stdout.strip() != "true":
            raise RuntimeError("Restore target already has custom database objects or roles")

        with tempfile.TemporaryDirectory(prefix="askmukthiguru-pg-recovery-") as tmp:
            roles, database = Path(tmp) / "roles.sql", Path(tmp) / "postgres.dump"
            with private_file(roles) as stream:
                run(
                    *src,
                    "pg_dumpall",
                    "-U",
                    "postgres",
                    "--roles-only",
                    "--no-role-passwords",
                    stdout=stream,
                )
            with private_file(database) as stream:
                run(*src, "pg_dump", "-U", "postgres", "-Fc", "postgres", stdout=stream)
            manifest = {file.name: sha256(file) for file in (roles, database)}
            started = monotonic()
            if manifest != {file.name: sha256(file) for file in (roles, database)}:
                raise RuntimeError("PostgreSQL backup checksum mismatch")
            # The bootstrap role already exists on the verified empty cluster.
            roles_sql = roles.read_bytes().splitlines(keepends=True)
            bootstrap = b"CREATE ROLE postgres;\n"
            if roles_sql.count(bootstrap) != 1:
                raise RuntimeError("Expected a single bootstrap role declaration")
            roles_sql.remove(bootstrap)
            run(*dst, *PSQL, "--single-transaction", "-f", "-", input=b"".join(roles_sql))
            with database.open("rb") as stream:
                run(
                    *dst,
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    "postgres",
                    "--single-transaction",
                    stdin=stream,
                )
            with (INTEGRATION / "postgres_recovery_verify.sql").open("rb") as verification:
                observed = run(*dst, *PSQL, "-f", "-", stdin=verification, stdout=subprocess.PIPE)
            rows = observed.stdout.decode().splitlines()
            if rows != EXPECTED:
                raise RuntimeError(f"Restored PostgreSQL fixture mismatch: {rows!r}")
            version = run(*dst, "postgres", "--version", stdout=subprocess.PIPE, text=True)
            return {
                "status": "PASS",
                "scope": "disposable PostgreSQL fixture",
                "postgres_version": version.stdout.strip(),
                "artifact_sha256": manifest,
                "restore_and_verify_seconds": round(monotonic() - started, 3),
                "newest_recovered_evidence": "2026-11-27T08:00:01Z",
                "checks": [
                    "counts",
                    "evidence-to-approval link",
                    "content checksum",
                    "validated foreign keys",
                    "ownership",
                    "role membership",
                    "password omission",
                    "row-level security",
                ],
            }
    finally:
        run(*compose, "down", "--volumes")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docker", default="docker", help="Docker executable")
    args = parser.parse_args()
    print(json.dumps(drill(args.docker), indent=2))


if __name__ == "__main__":
    main()
