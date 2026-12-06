"""Privacy-safe compliance log writes and account-erasure coordination."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest

from services import compliance_logger as module
from services.compliance_logger import _AUDIT_FILE_PREFIX, ComplianceLogger

USER_ID = "00000000-0000-4000-8000-000000000123"
OTHER_USER_ID = "00000000-0000-4000-8000-000000000456"


def _today_file(directory: Path) -> Path:
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    return directory / f"{_AUDIT_FILE_PREFIX}_{today}.jsonl"


def _records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line]


def _pseudonym(user_id: str) -> str:
    return f"erased:{hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}"


def _process_append_many(audit_dir: str, start, errors) -> None:
    logger = ComplianceLogger(audit_dir=Path(audit_dir))
    start.wait()
    try:
        for index in range(40):
            logger.write_record({"user_id": USER_ID, "action": f"process-{index}"})
            time.sleep(0.001)
    except BaseException as exc:  # surfaced in the parent process
        errors.put(repr(exc))


def _process_pseudonymize(audit_dir: str, start, errors) -> None:
    logger = ComplianceLogger(audit_dir=Path(audit_dir))
    start.wait()
    try:
        logger.pseudonymize_user(USER_ID)
    except BaseException as exc:  # surfaced in the parent process
        errors.put(repr(exc))


def test_write_record_uses_explicit_privacy_safe_allowlist(tmp_path):
    logger = ComplianceLogger(audit_dir=tmp_path / "audit")
    logger.write_record(
        {
            "ts": "2026-12-05T00:00:00+00:00",
            "user_id": USER_ID,
            "tenant_id": "tenant-a",
            "action": "delete_account",
            "status": "completed",
            "prompt_hash": "sha256:abc",
            "response_preview": "private answer",
            "error": "private provider diagnostic",
            "errors": [USER_ID],
            "result": {"user_id": USER_ID, "memory": "private"},
            "unreviewed_future_field": "private payload",
        }
    )

    [row] = _records(_today_file(tmp_path / "audit"))
    assert row == {
        "ts": "2026-12-05T00:00:00+00:00",
        "user_id": USER_ID,
        "tenant_id": "tenant-a",
        "action": "delete_account",
        "status": "completed",
        "prompt_hash": "sha256:abc",
    }


def test_pseudonymization_covers_fallback_is_idempotent_and_preserves_counts(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    primary = tmp_path / "primary"
    fallback = tmp_path / "logs"
    primary.mkdir()
    fallback.mkdir()
    logger = ComplianceLogger(audit_dir=primary)
    primary_file = _today_file(primary)
    fallback_file = _today_file(fallback)
    primary_file.write_text(
        json.dumps(
            {
                "user_id": USER_ID,
                "action": "chat",
                "result": {"answer": "private"},
                "errors": ["source excerpt"],
                "nested": {"error": "provider detail", "safe": "retained"},
            }
        )
        + "\n"
        + json.dumps({"user_id": OTHER_USER_ID, "action": "chat", "response_preview": "other"})
        + "\n",
        encoding="utf-8",
    )
    fallback_file.write_text(
        json.dumps({"user_id": USER_ID, "action": "gdpr_deletion_request", "error": "legacy"})
        + "\n",
        encoding="utf-8",
    )

    assert logger.pseudonymize_user(USER_ID) == 2
    assert logger.pseudonymize_user(USER_ID) == 0
    pseudo = _pseudonym(USER_ID)
    rows = _records(primary_file)
    fallback_rows = _records(fallback_file)
    assert len(rows) == 2 and len(fallback_rows) == 1
    assert rows[0]["user_id"] == pseudo
    assert "result" not in rows[0] and "errors" not in rows[0]
    assert rows[0]["nested"] == {"safe": "retained"}
    assert rows[1]["user_id"] == OTHER_USER_ID
    assert rows[1]["response_preview"] == "other"
    assert fallback_rows[0] == {"user_id": pseudo, "action": "gdpr_deletion_request"}

    # A late writer holding the raw authenticated identity is rewritten before
    # append, so it cannot reintroduce the identifier after erasure.
    logger.write_record({"user_id": USER_ID, "action": "late-in-flight-write"})
    assert _records(primary_file)[-1]["user_id"] == pseudo
    assert logger.list_sessions_for_user(USER_ID) == []
    assert logger.list_recent_failed_tenants_for_user(USER_ID) == set()


def test_write_falls_back_when_configured_directory_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    primary = tmp_path / "primary"
    logger = ComplianceLogger(audit_dir=primary)
    original = module._get_audit_path

    def unavailable_primary(base_dir=module._DEFAULT_AUDIT_DIR):
        if base_dir == primary:
            raise OSError("fixture unavailable")
        return original(base_dir)

    monkeypatch.setattr(module, "_get_audit_path", unavailable_primary)
    logger.write_record({"user_id": USER_ID, "action": "delete_account", "status": "completed"})

    [row] = _records(_today_file(tmp_path / "logs"))
    assert row["user_id"] == USER_ID
    assert row["action"] == "delete_account"


def test_erasure_attempts_fallback_even_when_primary_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    primary = tmp_path / "primary"
    fallback = tmp_path / "logs"
    logger = ComplianceLogger(audit_dir=primary)
    fallback.mkdir()
    fallback_file = _today_file(fallback)
    fallback_file.write_text(
        json.dumps({"user_id": USER_ID, "action": "delete_account"}) + "\n",
        encoding="utf-8",
    )
    original_lock = module._audit_directory_lock

    class _PrimaryLockFailure:
        def __enter__(self):
            raise OSError("primary unavailable")

        def __exit__(self, *_args):
            return False

    def fail_primary(directory):
        if directory == primary:
            return _PrimaryLockFailure()
        return original_lock(directory)

    monkeypatch.setattr(module, "_audit_directory_lock", fail_primary)
    with pytest.raises(OSError, match="could not be verified"):
        logger.pseudonymize_user(USER_ID)
    assert _records(fallback_file)[0]["user_id"] == _pseudonym(USER_ID)


def test_primary_identity_is_retained_and_erasure_fails_closed_on_primary_failure(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    primary = tmp_path / "configured-primary"
    fallback = tmp_path / "logs"
    fallback.mkdir()
    fallback_file = _today_file(fallback)
    fallback_file.write_text(
        json.dumps({"user_id": USER_ID, "action": "delete_account"}) + "\n",
        encoding="utf-8",
    )
    original_mkdir = Path.mkdir

    def fail_primary(path, *args, **kwargs):
        if path == primary:
            raise PermissionError("primary unavailable")
        return original_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_primary)
    logger = ComplianceLogger(audit_dir=primary)
    assert logger._audit_dir == primary
    with pytest.raises(OSError, match="could not be verified"):
        logger.pseudonymize_user(USER_ID)
    assert _records(fallback_file)[0]["user_id"] == _pseudonym(USER_ID)


def test_real_logger_preserves_only_valid_failed_tenant_retry_ids(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logger = ComplianceLogger(audit_dir=tmp_path / "audit")
    logger.write_record(
        {
            "user_id": USER_ID,
            "action": "gdpr_deletion_request",
            "status": "purge_incomplete",
            "tenant_ids": ["tenant-a", "tenant/bad"],
            "failed_tenants": {"tenant-a": "raw error with user text", "tenant-b": USER_ID},
            "errors": ["raw error"],
            "result": {"user_id": USER_ID},
        }
    )

    [record] = logger.list_sessions_for_user(USER_ID)
    assert "tenant_ids" not in record
    assert record["failed_tenants"] == ["tenant-a", "tenant-b"]
    assert "errors" not in record and "result" not in record
    assert logger.list_recent_failed_tenants_for_user(USER_ID) == {
        "tenant-a",
        "tenant-b",
    }


def test_erasure_parses_jsonl_with_unicode_line_separator(tmp_path):
    logger = ComplianceLogger(audit_dir=tmp_path / "audit")
    path = _today_file(tmp_path / "audit")
    path.write_text(
        json.dumps(
            {
                "user_id": USER_ID,
                "action": "chat\u2028audit",
                "session_id": "session-secret",
                "response": "private\u2028answer",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    assert logger.pseudonymize_user(USER_ID) == 1
    [record] = _records(path)
    assert record == {"user_id": _pseudonym(USER_ID), "action": "chat\u2028audit"}


def test_erasure_scrubs_legacy_already_pseudonymized_rows_idempotently(tmp_path):
    logger = ComplianceLogger(audit_dir=tmp_path / "audit")
    path = _today_file(tmp_path / "audit")
    path.write_text(
        json.dumps(
            {
                "user_id": _pseudonym(USER_ID),
                "action": "gdpr_deletion_request",
                "session_id": "legacy-session-secret",
                "nested": {"error": "legacy private detail", "safe": "retained"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert logger.pseudonymize_user(USER_ID) == 1
    [record] = _records(path)
    assert record == {
        "user_id": _pseudonym(USER_ID),
        "action": "gdpr_deletion_request",
        "nested": {"safe": "retained"},
    }
    assert logger.pseudonymize_user(USER_ID) == 0


def test_list_sessions_selects_latest_dates_across_primary_and_fallback(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    primary = tmp_path / "z-primary"
    fallback = tmp_path / "logs"
    primary.mkdir()
    fallback.mkdir()
    logger = ComplianceLogger(audit_dir=primary)
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    old_date = "2000-01-01"
    (primary / f"{_AUDIT_FILE_PREFIX}_{old_date}.jsonl").write_text(
        json.dumps({"user_id": USER_ID, "action": "old"}) + "\n", encoding="utf-8"
    )
    latest_primary = primary / f"{_AUDIT_FILE_PREFIX}_{today}.jsonl"
    latest_fallback = fallback / f"{_AUDIT_FILE_PREFIX}_{today}.jsonl"
    for path, action in ((latest_primary, "latest-primary"), (latest_fallback, "latest-fallback")):
        path.write_text(json.dumps({"user_id": USER_ID, "action": action}) + "\n", encoding="utf-8")

    latest = logger.list_sessions_for_user(USER_ID, days=1)
    assert {record["action"] for record in latest} == {"latest-primary", "latest-fallback"}


def test_retention_cleanup_waits_for_atomic_erasure_rewrite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    audit_dir = tmp_path / "audit"
    logger = ComplianceLogger(audit_dir=audit_dir)
    old_path = audit_dir / f"{_AUDIT_FILE_PREFIX}_2000-01-01.jsonl"
    old_path.write_text(json.dumps({"user_id": USER_ID, "action": "old"}) + "\n", encoding="utf-8")
    rewrite_started = threading.Event()
    allow_rewrite = threading.Event()
    cleanup_started = threading.Event()
    cleanup_done = threading.Event()
    results: list[int] = []
    errors: list[BaseException] = []
    original_replace = module.os.replace

    def pause_audit_replace(source, destination):
        if Path(destination) == old_path:
            rewrite_started.set()
            if not allow_rewrite.wait(timeout=5):
                raise TimeoutError("test did not release audit rewrite")
        return original_replace(source, destination)

    monkeypatch.setattr(module.os, "replace", pause_audit_replace)

    def erase():
        try:
            logger.pseudonymize_user(USER_ID)
        except BaseException as exc:  # surfaced in the main test thread
            errors.append(exc)

    def cleanup():
        cleanup_started.set()
        try:
            results.append(
                module.cleanup_compliance_audit_files(retention_days=1, base_dir=audit_dir)
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            cleanup_done.set()

    eraser = threading.Thread(target=erase)
    eraser.start()
    assert rewrite_started.wait(timeout=5)
    cleaner = threading.Thread(target=cleanup)
    cleaner.start()
    assert cleanup_started.wait(timeout=5)
    time.sleep(0.05)
    assert not cleanup_done.is_set()
    allow_rewrite.set()
    eraser.join(timeout=5)
    cleaner.join(timeout=5)

    assert not eraser.is_alive() and not cleaner.is_alive()
    assert errors == []
    assert results == [1]
    assert not old_path.exists()


@pytest.mark.parametrize(
    ("newer_status", "newer_failed", "expected"),
    [
        ("completed", [], set()),
        ("purge_incomplete", ["new-tenant"], {"new-tenant"}),
    ],
)
def test_retry_tenant_lookup_uses_global_timestamp_order_and_keeps_export_raw_only(
    tmp_path, monkeypatch, newer_status, newer_failed, expected
):
    monkeypatch.chdir(tmp_path)
    primary = tmp_path / "z-primary"
    fallback = tmp_path / "logs"
    primary.mkdir()
    fallback.mkdir()
    logger = ComplianceLogger(audit_dir=primary)
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    older_fallback = fallback / f"{_AUDIT_FILE_PREFIX}_{today}.jsonl"
    newer_primary = primary / f"{_AUDIT_FILE_PREFIX}_{today}.jsonl"
    older_fallback.write_text(
        json.dumps(
            {
                "ts": "2026-12-05T10:00:00+00:00",
                "user_id": USER_ID,
                "action": "gdpr_deletion_request",
                "status": "purge_incomplete",
                "failed_tenants": ["old-tenant"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    newer_primary.write_text(
        json.dumps(
            {
                "ts": "2026-12-05T11:00:00+00:00",
                "user_id": _pseudonym(USER_ID),
                "action": "gdpr_deletion_request",
                "status": newer_status,
                "failed_tenants": newer_failed,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert logger.list_recent_failed_tenants_for_user(USER_ID) == expected
    assert logger.list_sessions_for_user(USER_ID)[0]["failed_tenants"] == ["old-tenant"]


def test_audit_reads_skip_blank_lines_and_files_removed_after_discovery(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    primary = tmp_path / "primary"
    fallback = tmp_path / "logs"
    primary.mkdir()
    fallback.mkdir()
    logger = ComplianceLogger(audit_dir=primary)
    disappearing = _today_file(primary)
    surviving = _today_file(fallback)
    disappearing.write_text(
        json.dumps({"user_id": USER_ID, "action": "must-not-be-read"}) + "\n",
        encoding="utf-8",
    )
    surviving.write_text(
        "\n   \n"
        + json.dumps(
            {
                "ts": datetime.now(tz=UTC).isoformat(),
                "user_id": USER_ID,
                "action": "gdpr_deletion_request",
                "status": "purge_incomplete",
                "failed_tenants": ["tenant-a"],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    original_lock = module._audit_directory_lock

    @contextmanager
    def remove_discovered_file(directory):
        if directory == primary:
            disappearing.unlink(missing_ok=True)
        with original_lock(directory):
            yield

    monkeypatch.setattr(module, "_audit_directory_lock", remove_discovered_file)
    [record] = logger.list_sessions_for_user(USER_ID)
    assert record["action"] == "gdpr_deletion_request"
    assert logger.list_recent_failed_tenants_for_user(USER_ID) == {"tenant-a"}


def test_concurrent_append_and_pseudonymization_do_not_lose_or_restore_raw_user_id(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    logger = ComplianceLogger(audit_dir=tmp_path / "audit")
    path = _today_file(tmp_path / "audit")
    for index in range(20):
        logger.write_record({"user_id": USER_ID, "action": f"before-{index}"})

    start = threading.Barrier(3)
    failures: list[BaseException] = []

    def append_many():
        try:
            start.wait()
            for index in range(40):
                logger.write_record({"user_id": USER_ID, "action": f"during-{index}"})
        except BaseException as exc:  # surfaced in the main test thread
            failures.append(exc)

    def anonymize():
        try:
            start.wait()
            logger.pseudonymize_user(USER_ID)
        except BaseException as exc:
            failures.append(exc)

    appender = threading.Thread(target=append_many)
    eraser = threading.Thread(target=anonymize)
    appender.start()
    eraser.start()
    start.wait()
    appender.join(timeout=5)
    eraser.join(timeout=5)

    assert not appender.is_alive() and not eraser.is_alive()
    assert failures == []
    rows = _records(path)
    assert len(rows) == 60
    assert all(row["user_id"] == _pseudonym(USER_ID) for row in rows)


def test_process_lock_serializes_append_and_rewrite(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    audit_dir = tmp_path / "audit"
    logger = ComplianceLogger(audit_dir=audit_dir)
    path = _today_file(audit_dir)
    logger.write_record({"user_id": USER_ID, "action": "before-process-race"})

    context = multiprocessing.get_context("fork")
    start = context.Event()
    errors = context.Queue()
    appender = context.Process(target=_process_append_many, args=(str(audit_dir), start, errors))
    eraser = context.Process(target=_process_pseudonymize, args=(str(audit_dir), start, errors))
    appender.start()
    eraser.start()
    start.set()
    appender.join(timeout=10)
    eraser.join(timeout=10)

    assert not appender.is_alive() and not eraser.is_alive()
    assert appender.exitcode == 0 and eraser.exitcode == 0
    assert errors.empty()
    rows = _records(path)
    assert len(rows) == 41
    assert all(row["user_id"] == _pseudonym(USER_ID) for row in rows)


def test_pseudonymization_raises_if_atomic_rewrite_fails(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    logger = ComplianceLogger(audit_dir=tmp_path / "audit")
    path = _today_file(tmp_path / "audit")
    path.write_text(json.dumps({"user_id": USER_ID, "action": "chat"}) + "\n", encoding="utf-8")

    def fail_replace(*_args, **_kwargs):
        raise OSError("fixture write failed")

    monkeypatch.setattr(module.os, "replace", fail_replace)
    with pytest.raises(OSError):
        logger.pseudonymize_user(USER_ID)


def test_audit_file_enumeration_failure_blocks_erasure_and_retention(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    audit_dir = tmp_path / "audit"
    logger = ComplianceLogger(audit_dir=audit_dir)
    raw_path = _today_file(audit_dir)
    raw_path.write_text(json.dumps({"user_id": USER_ID, "action": "chat"}) + "\n", encoding="utf-8")
    original_iterdir = Path.iterdir

    def inaccessible(path):
        if path == audit_dir:
            raise PermissionError("cannot enumerate audit directory")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", inaccessible)
    with pytest.raises(OSError, match="could not be verified"):
        logger.pseudonymize_user(USER_ID)
    with pytest.raises(PermissionError):
        module.cleanup_compliance_audit_files(retention_days=1, base_dir=audit_dir)
    assert _records(raw_path)[0]["user_id"] == USER_ID
