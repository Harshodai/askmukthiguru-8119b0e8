"""Read-only inventory of tenant PDF objects; this module never removes objects.

An absent registry row is not a deletion verdict: an earlier registration RPC can
still commit after its caller times out. Destructive reconciliation requires a
durable registration fence shared by every uploader and the collector.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import time
from dataclasses import dataclass
from typing import Any

from ingest.canonical_pdf_intake import MAX_PDF_BYTES, _check_tenant

_SHA = re.compile(r"[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class PDFObjectObservation:
    source_sha256: str
    status: str


def inspect_pdf_object(
    client: Any, storage_dir: str, tenant_id: str, source_sha256: str, *, min_age_s: float
) -> PDFObjectObservation:
    """Inspect one explicit tenant/key without parsing untrusted PDF content or deleting it."""
    _check_tenant(tenant_id)
    if not isinstance(source_sha256, str) or not _SHA.fullmatch(source_sha256):
        raise ValueError("A lowercase SHA-256 is required")
    if not storage_dir or not math.isfinite(min_age_s) or min_age_s <= 0:
        raise ValueError("Storage and a positive minimum age are required")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    dir_flags = flags | os.O_DIRECTORY
    descriptors = []
    try:
        root = os.open(storage_dir, dir_flags)
        descriptors.append(root)
        tenant = os.open(tenant_id, dir_flags, dir_fd=root)
        descriptors.append(tenant)
        shard = os.open(source_sha256[:2], dir_flags, dir_fd=tenant)
        descriptors.append(shard)
        fd = os.open(f"{source_sha256}.pdf", flags, dir_fd=shard)
        descriptors.append(fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= MAX_PDF_BYTES:
            return PDFObjectObservation(source_sha256, "invalid_object")
        if time.time() - before.st_mtime < min_age_s:
            return PDFObjectObservation(source_sha256, "too_recent")
        digest = hashlib.sha256()
        remaining = MAX_PDF_BYTES + 1
        while remaining and (block := os.read(fd, min(1024 * 1024, remaining))):
            digest.update(block)
            remaining -= len(block)
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ) or digest.hexdigest() != source_sha256:
            return PDFObjectObservation(source_sha256, "invalid_object")
        response = (
            client.table("pdf_source_objects")
            .select("source_sha256")
            .eq("tenant_id", tenant_id)
            .eq("source_sha256", source_sha256)
            .execute()
        )
        if not isinstance(response.data, list):
            raise RuntimeError("PDF registry returned an invalid response")
        return PDFObjectObservation(source_sha256, "registered" if response.data else "unconfirmed")
    except FileNotFoundError:
        return PDFObjectObservation(source_sha256, "missing")
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
