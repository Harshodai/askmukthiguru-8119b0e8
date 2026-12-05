"""
Unit 24 — Compliance & Audit Logging

Provides local operational audit logging for LLM interactions. These technical
controls do not certify legal compliance.

Design decisions:
  - Prompts are SHA-256 hashed — plaintext is not stored, but hashes can be linkable.
  - Response and error text are not stored; only operational metadata is retained.
  - Tenant ID and user ID are stored for data deletion requests (GDPR Art. 17).
  - Log format: newline-delimited JSON (NDJSON) for easy streaming / ingestion.
  - Storage: local JSONL files in the configured directory.
    Prompt hashes and stable user pseudonyms remain linkable data.
    Rotate daily using a timestamp suffix.

Log record schema:
  {
    "ts": "ISO-8601",            # UTC timestamp
    "tenant_id": "...",          # From TenantContext
    "user_id": "...",            # From auth JWT (sub claim)
    "session_id": "...",         # Request-level UUID
    "action": "generate|stream|classify",
    "model": "gemma3:12b|...",
    "prompt_hash": "sha256:...", # Hash of system+user prompts
    "tokens_in": 123,            # Estimated input tokens
    "tokens_out": 456,           # Estimated output tokens
    "latency_ms": 789,           # Wall-clock ms
    "status": "ok|error",        # Outcome
    # Error details are never persisted; only status is retained.
    "legal_basis": "consent",    # GDPR Art. 6 basis (optional)
    "consent_receipt_id": "...", # Consent ledger receipt (optional)
    "retention_days": 365        # Retention period (optional)
  }
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import tempfile
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# -----------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------
_DEFAULT_AUDIT_DIR = Path(
    os.environ.get("COMPLIANCE_AUDIT_DIR", "/app/logs" if Path("/app").exists() else "logs")
)
_AUDIT_FILE_PREFIX = "compliance_audit"
_AUDIT_LOCK_NAME = ".compliance_audit.lock"
_ERASURE_TOMBSTONES = ".compliance_audit_erased_users.json"
_SAFE_RECORD_FIELDS = frozenset(
    {
        "ts",
        "tenant_id",
        "user_id",
        "request_id",
        "action",
        "model",
        "prompt_hash",
        "tokens_in",
        "tokens_out",
        "latency_ms",
        "status",
        "legal_basis",
        "consent_receipt_id",
        "retention_days",
        "tenant_ids",
        "failed_tenants",
    }
)
_SENSITIVE_RECORD_FIELDS = frozenset(
    {
        "response",
        "response_preview",
        "prompt",
        "prompt_text",
        "system_prompt",
        "user_prompt",
        "answer",
        "teaching",
        "error",
        "errors",
        "error_message",
        "result",
        "request_body",
        "response_body",
        "session_id",
        "traceback",
        "stack",
    }
)
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _get_audit_path(base_dir: Path = _DEFAULT_AUDIT_DIR) -> Path:
    """Return today's NDJSON audit log file path."""
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    return base_dir / f"{_AUDIT_FILE_PREFIX}_{today}.jsonl"


def _hash_prompt(text: str) -> str:
    """Return a deterministic prompt hash without storing prompt plaintext.

    Hashes can still be linkable and are not an anonymization guarantee.
    """
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _audit_directories(primary: Path) -> list[Path]:
    """Return configured and fallback audit dirs once, in deterministic order."""
    paths: list[Path] = []
    seen: set[str] = set()
    for candidate in (primary, Path("logs")):
        key = str(candidate.absolute())
        if key not in seen:
            seen.add(key)
            paths.append(candidate)
    return paths


def _audit_files(directory: Path) -> list[Path]:
    """List audit files without pathlib.glob's silent permission-error handling."""
    try:
        return sorted(
            path
            for path in directory.iterdir()
            if path.name.startswith(f"{_AUDIT_FILE_PREFIX}_") and path.name.endswith(".jsonl")
        )
    except FileNotFoundError:
        return []


@contextmanager
def _audit_directory_lock(directory: Path) -> Iterator[None]:
    """Coordinate append, export and rewrite across threads and processes."""
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / _AUDIT_LOCK_NAME
    process_key = str(lock_path.absolute())
    with _PROCESS_LOCKS_GUARD:
        process_lock = _PROCESS_LOCKS.setdefault(process_key, threading.RLock())
    with process_lock:
        with lock_path.open("a", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _strip_sensitive_fields(value: object) -> object:
    """Remove known content-bearing legacy keys recursively."""
    if isinstance(value, dict):
        return {
            key: _strip_sensitive_fields(item)
            for key, item in value.items()
            if str(key).casefold() not in _SENSITIVE_RECORD_FIELDS
        }
    if isinstance(value, list):
        return [_strip_sensitive_fields(item) for item in value]
    return value


def _user_digest(user_id: str) -> str:
    return hashlib.sha256(user_id.encode("utf-8")).hexdigest()


def _safe_tenant_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 128
        and all(character.isalnum() or character in "-_." for character in value)
    )


def _read_erasure_tombstones(directory: Path) -> dict[str, str]:
    path = directory / _ERASURE_TOMBSTONES
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not isinstance(item, str) for key, item in value.items()
    ):
        raise ValueError("Compliance erasure tombstone file is invalid")
    return value


def _write_erasure_tombstones(directory: Path, tombstones: dict[str, str]) -> None:
    path = directory / _ERASURE_TOMBSTONES
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            json.dump(tombstones, tmp_file, sort_keys=True)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _pseudonymize_directory(directory: Path, user_id: str, pseudo_id: str) -> int:
    """Scrub one audit directory while holding its append/rewrite lock."""
    updated_count = 0
    with _audit_directory_lock(directory):
        tombstones = _read_erasure_tombstones(directory)
        tombstones[_user_digest(user_id)] = pseudo_id
        _write_erasure_tombstones(directory, tombstones)
        for path in _audit_files(directory):
            # File iteration splits only at physical newline delimiters. str.splitlines()
            # also treats valid JSON string characters such as U+2028 as separators.
            with path.open("r", encoding="utf-8", newline="") as source:
                raw_lines = source.readlines()
            file_changed = False
            new_lines: list[str] = []
            file_updates = 0
            for raw_line in raw_lines:
                stripped = raw_line.strip()
                if not stripped:
                    new_lines.append(raw_line)
                    continue
                try:
                    rec = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Compliance audit file {path.name} contains an unreadable record"
                    ) from exc
                if isinstance(rec, dict) and rec.get("user_id") in {user_id, pseudo_id}:
                    scrubbed = _strip_sensitive_fields(rec)
                    assert isinstance(scrubbed, dict)
                    scrubbed["user_id"] = pseudo_id
                    if scrubbed != rec:
                        new_lines.append(json.dumps(scrubbed, ensure_ascii=False) + "\n")
                        file_changed = True
                        file_updates += 1
                    else:
                        new_lines.append(raw_line)
                else:
                    new_lines.append(raw_line)

            if not file_changed:
                continue

            tmp_path: Optional[Path] = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=path.parent,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp_file:
                    tmp_path = Path(tmp_file.name)
                    tmp_file.writelines(new_lines)
                    tmp_file.flush()
                    os.fsync(tmp_file.fileno())
                os.replace(tmp_path, path)
            except OSError:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                raise
            updated_count += file_updates
    return updated_count


def cleanup_compliance_audit_files(
    retention_days: int = 90, base_dir: Optional[Path] = None
) -> int:
    """Purge compliance_audit_YYYY-MM-DD.jsonl files older than retention_days (AMK-C-004)."""
    target_dir = base_dir if base_dir is not None else _DEFAULT_AUDIT_DIR
    try:
        target_dir.stat()
    except FileNotFoundError:
        return 0

    now = datetime.now(tz=UTC)
    cutoff = now - timedelta(days=retention_days)
    purged_count = 0

    with _audit_directory_lock(target_dir):
        for path in _audit_files(target_dir):
            try:
                date_str = path.stem.replace(f"{_AUDIT_FILE_PREFIX}_", "")
                file_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
                if file_date < cutoff:
                    path.unlink(missing_ok=True)
                    purged_count += 1
                    logger.info("Purged expired compliance audit file: %s", path.name)
            except Exception as e:
                logger.warning("Error evaluating compliance audit file %s: %s", path.name, e)

    return purged_count


# -----------------------------------------------------------------------
# ComplianceLogger
# -----------------------------------------------------------------------


class ComplianceLogger:
    """Local operational audit logger for LLM interactions.

    Its field allowlist and erasure helpers are technical controls, not legal
    certification. Prompt hashes and erased-user pseudonyms remain linkable.

    Writes and privacy rewrites share an advisory directory lock so an append
    cannot be lost when a JSONL file is atomically replaced during erasure.

    Usage::

        logger = ComplianceLogger()
        session_id = logger.start_session(tenant_id, user_id)

        with logger.record(session_id, action="generate", model="gemma3:12b") as ctx:
            ctx.log_prompt(system_prompt, user_prompt)
            result = await ollama.generate(...)
            ctx.log_response(result, tokens_in=100, tokens_out=50)
    """

    def __init__(self, audit_dir: Optional[Path] = None) -> None:
        self._audit_dir = audit_dir or _DEFAULT_AUDIT_DIR
        try:
            self._audit_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # Keep the configured identity: callers must know the primary store
            # was unavailable even if writes can use the local fallback.
            logger.warning(
                "ComplianceLogger: cannot create configured audit directory (%s)",
                type(exc).__name__,
            )

    # ---- Session API ----

    def start_session(self, tenant_id: str = "default", user_id: str = "") -> str:
        """Generate a new session ID for a single request lifecycle."""
        return str(uuid.uuid4())

    # ---- Low-level record writing ----

    def write_record(self, record: dict) -> None:
        """Append a single audit record to today's JSONL file."""
        safe_record = {
            key: value
            for key, value in record.items()
            if key in _SAFE_RECORD_FIELDS
            and (value is None or isinstance(value, (str, int, float, bool)))
        }
        for list_field in ("tenant_ids",):
            values = record.get(list_field)
            if isinstance(values, list) and all(_safe_tenant_id(value) for value in values):
                safe_record[list_field] = list(dict.fromkeys(values))
        failed_tenants = record.get("failed_tenants")
        if isinstance(failed_tenants, dict):
            tenant_values = list(failed_tenants)
        elif isinstance(failed_tenants, list):
            tenant_values = failed_tenants
        else:
            tenant_values = None
        if tenant_values is not None and all(_safe_tenant_id(value) for value in tenant_values):
            # Preserve the retryable tenant set without persisting arbitrary
            # error/result values that accompanied it in legacy records.
            safe_record["failed_tenants"] = list(dict.fromkeys(tenant_values))
        errors: list[Exception] = []
        for directory in _audit_directories(self._audit_dir):
            try:
                with _audit_directory_lock(directory):
                    user_id = safe_record.get("user_id")
                    if isinstance(user_id, str) and user_id:
                        safe_record["user_id"] = _read_erasure_tombstones(directory).get(
                            _user_digest(user_id), user_id
                        )
                    encoded = json.dumps(safe_record, ensure_ascii=False) + "\n"
                    path = _get_audit_path(directory)
                    with path.open("a", encoding="utf-8") as stream:
                        stream.write(encoded)
                        stream.flush()
                        os.fsync(stream.fileno())
                return
            except (OSError, ValueError) as exc:
                errors.append(exc)
        logger.error("ComplianceLogger: audit write failed in primary and fallback directories")
        raise OSError("Compliance audit record could not be written") from errors[-1]

    # ---- High-level convenience API ----

    def log_interaction(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        action: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        response: str,
        tokens_in: int = 0,
        tokens_out: int = 0,
        latency_ms: float = 0.0,
        status: str = "ok",
        error: Optional[str] = None,
        legal_basis: Optional[str] = None,
        consent_receipt_id: Optional[str] = None,
        retention_days: Optional[int] = None,
    ) -> None:
        """Log a single completed LLM interaction."""
        combined_prompt = system_prompt + "\n" + user_prompt
        record = {
            "ts": datetime.now(tz=UTC).isoformat(),
            "tenant_id": tenant_id,
            "user_id": user_id,
            "session_id": session_id,
            "action": action,
            "model": model,
            "prompt_hash": _hash_prompt(combined_prompt),
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "latency_ms": round(latency_ms, 2),
            "status": status,
        }
        # GDPR Art. 6/17 metadata — written only when the caller supplies it so
        # existing call sites keep the historical schema unchanged.
        if legal_basis:
            record["legal_basis"] = legal_basis
        if consent_receipt_id:
            record["consent_receipt_id"] = consent_receipt_id
        if retention_days is not None:
            if (
                isinstance(retention_days, bool)
                or not isinstance(retention_days, int)
                or retention_days < 0
            ):
                raise ValueError(
                    f"retention_days must be a non-negative integer, got {retention_days!r}"
                )
            record["retention_days"] = retention_days
        self.write_record(record)

    def log_error(
        self,
        *,
        tenant_id: str,
        user_id: str,
        session_id: str,
        action: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        error: str,
        latency_ms: float = 0.0,
    ) -> None:
        """Log a failed interaction with error details."""
        self.log_interaction(
            tenant_id=tenant_id,
            user_id=user_id,
            session_id=session_id,
            action=action,
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            response="",
            latency_ms=latency_ms,
            status="error",
            error=error,
        )

    # ---- GDPR data deletion support ----

    def list_sessions_for_user(self, user_id: str, days: int = 30) -> list[dict]:
        """Return all audit records for a specific user ID (for GDPR Art. 17 requests).

        Reads up to ``days`` of log files. Does NOT return prompt content (hashed only).
        """
        if days <= 0:
            return []
        records: list[dict] = []
        files_by_date: dict[datetime, list[Path]] = {}
        for directory in _audit_directories(self._audit_dir):
            if directory.exists():
                for path in _audit_files(directory):
                    date_text = path.stem.removeprefix(f"{_AUDIT_FILE_PREFIX}_")
                    try:
                        file_date = datetime.strptime(date_text, "%Y-%m-%d")
                    except ValueError:
                        continue
                    files_by_date.setdefault(file_date, []).append(path)
        recent_dates = sorted(files_by_date)[-days:]
        recent_files = [path for day in recent_dates for path in files_by_date[day]]
        for path in sorted(recent_files, key=lambda item: (item.stem, str(item.parent))):
            try:
                with _audit_directory_lock(path.parent):
                    with path.open("r", encoding="utf-8") as stream:
                        for line in stream:
                            if not line.strip():
                                continue
                            rec = json.loads(line)
                            if isinstance(rec, dict) and rec.get("user_id") == user_id:
                                records.append(rec)
            except FileNotFoundError:
                # Retention may remove a discovered file before this read lock.
                continue
        return records

    def list_recent_failed_tenants_for_user(self, user_id: str) -> set[str]:
        """Return failed tenant IDs from the latest eligible deletion audit event.

        This retry-only lookup recognizes pseudonymized IDs internally. It is
        deliberately separate from ``list_sessions_for_user`` so exports never
        expose records under a pseudonymous identity after erasure.
        """
        if not user_id:
            return set()
        pseudonym = f"erased:{hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}"
        eligible = {"completed", "purge_failed", "purge_incomplete"}
        candidates: list[tuple[datetime, int, str, int, dict]] = []
        files: list[tuple[datetime, Path]] = []
        for directory in _audit_directories(self._audit_dir):
            for path in _audit_files(directory):
                text = path.stem.removeprefix(f"{_AUDIT_FILE_PREFIX}_")
                try:
                    file_date = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=UTC)
                except ValueError:
                    continue
                files.append((file_date, path))
        for file_date, path in sorted(files, key=lambda item: (item[0], str(item[1]))):
            try:
                with _audit_directory_lock(path.parent):
                    with path.open("r", encoding="utf-8", newline="") as stream:
                        for line_number, line in enumerate(stream):
                            if not line.strip():
                                continue
                            record = json.loads(line)
                            if not isinstance(record, dict) or record.get("user_id") not in {
                                user_id,
                                pseudonym,
                            }:
                                continue
                            if (
                                record.get("action") != "gdpr_deletion_request"
                                or record.get("status") not in eligible
                            ):
                                continue
                            timestamp = file_date
                            raw_timestamp = record.get("ts")
                            if isinstance(raw_timestamp, str):
                                try:
                                    parsed = datetime.fromisoformat(
                                        raw_timestamp.replace("Z", "+00:00")
                                    )
                                    timestamp = (
                                        parsed.replace(tzinfo=UTC)
                                        if parsed.tzinfo is None
                                        else parsed.astimezone(UTC)
                                    )
                                except ValueError:
                                    pass
                            candidates.append(
                                (timestamp, line_number, str(path), len(candidates), record)
                            )
            except FileNotFoundError:
                continue
        if not candidates:
            return set()
        record = max(candidates, key=lambda item: (item[0], item[2], item[1], item[3]))[4]
        failed = record.get("failed_tenants")
        values = list(failed) if isinstance(failed, dict) else failed
        if not isinstance(values, list) or not all(_safe_tenant_id(value) for value in values):
            return set()
        return set(values)

    def pseudonymize_user(self, user_id: str) -> int:
        """Replace raw ``user_id`` with a stable SHA-256 pseudonym across JSONL audit logs.

        Preserves audit record counts and action/status metadata (including
        ``gdpr_deletion_request`` records) while stripping the raw ``user_id`` PII.
        The stable pseudonym remains linkable personal data; its retention policy
        is an owner/legal decision and must not be inferred from local erasure.
        Rewrites modified files atomically via temporary file + ``os.replace``.
        """
        if not user_id:
            return 0

        pseudo_id = f"erased:{hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}"
        updated_count = 0
        failures: list[Exception] = []
        for directory in _audit_directories(self._audit_dir):
            try:
                updated_count += _pseudonymize_directory(directory, user_id, pseudo_id)
            except (OSError, ValueError) as exc:
                failures.append(exc)

        if failures:
            raise OSError("Compliance audit erasure could not be verified") from failures[0]

        return updated_count


# -----------------------------------------------------------------------
# Singleton
# -----------------------------------------------------------------------
_compliance_logger: Optional[ComplianceLogger] = None


def get_compliance_logger() -> ComplianceLogger:
    """Return the singleton ComplianceLogger instance."""
    global _compliance_logger
    if _compliance_logger is None:
        _compliance_logger = ComplianceLogger()
    return _compliance_logger
