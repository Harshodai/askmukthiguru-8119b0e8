"""
Unit 24 — Compliance & Audit Logging

Provides GDPR-safe audit logging for all LLM interactions.

Design decisions:
  - Prompts are SHA-256 hashed — plaintext is NEVER stored.
  - Response and error text are not stored; only operational metadata is retained.
  - Tenant ID and user ID are stored for data deletion requests (GDPR Art. 17).
  - Log format: newline-delimited JSON (NDJSON) for easy streaming / ingestion.
  - Storage: local JSONL file (compliance_audit.jsonl in the backend directory).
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
    "error": "..."               # Only on status=error
    "legal_basis": "consent",    # GDPR Art. 6 basis (optional)
    "consent_receipt_id": "...", # Consent ledger receipt (optional)
    "retention_days": 365        # Retention period (optional)
  }
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import uuid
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


def _get_audit_path(base_dir: Path = _DEFAULT_AUDIT_DIR) -> Path:
    """Return today's NDJSON audit log file path."""
    today = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    return base_dir / f"{_AUDIT_FILE_PREFIX}_{today}.jsonl"


def _hash_prompt(text: str) -> str:
    """SHA-256 hash of the prompt text — GDPR-safe, no plaintext stored."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def cleanup_compliance_audit_files(
    retention_days: int = 90, base_dir: Optional[Path] = None
) -> int:
    """Purge compliance_audit_YYYY-MM-DD.jsonl files older than retention_days (AMK-C-004)."""
    target_dir = base_dir if base_dir is not None else _DEFAULT_AUDIT_DIR
    if not target_dir.exists():
        return 0

    now = datetime.now(tz=UTC)
    cutoff = now - timedelta(days=retention_days)
    purged_count = 0

    for path in target_dir.glob(f"{_AUDIT_FILE_PREFIX}_*.jsonl"):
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
    """GDPR-compliant audit logger for all LLM interactions.

    Thread-safe: each write is a single ``f.write()`` call which is atomic on
    POSIX-compliant filesystems for writes < PIPE_BUF (~4 KB).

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
            # In sandboxed / read-only environments, fall back to local dir
            logger.warning(
                f"ComplianceLogger: cannot create {self._audit_dir}: {exc}. Falling back to ./logs/"
            )
            self._audit_dir = Path("logs")
            try:
                self._audit_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                # Gracefully ignore when logger/socket is closed
                pass

    # ---- Session API ----

    def start_session(self, tenant_id: str = "default", user_id: str = "") -> str:
        """Generate a new session ID for a single request lifecycle."""
        return str(uuid.uuid4())

    # ---- Low-level record writing ----

    def write_record(self, record: dict) -> None:
        """Append a single audit record to today's JSONL file."""
        # Audit logs need outcome and timing metadata, not user-authored or
        # model-generated content. Also sanitize callers that write records
        # directly instead of going through log_interaction().
        safe_record = dict(record)
        safe_record.pop("response_preview", None)
        safe_record.pop("error", None)
        try:
            path = _get_audit_path(self._audit_dir)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(safe_record, ensure_ascii=False) + "\n")
        except OSError as exc:
            try:
                fallback_path = _get_audit_path(Path("logs"))
                fallback_path.parent.mkdir(parents=True, exist_ok=True)
                with fallback_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(safe_record, ensure_ascii=False) + "\n")
            except OSError as fallback_exc:
                logger.error(
                    f"ComplianceLogger: failed to write audit record: {exc} (fallback failed: {fallback_exc})"
                )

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
        records = []
        for path in sorted(self._audit_dir.glob(f"{_AUDIT_FILE_PREFIX}_*.jsonl"))[-days:]:
            try:
                with path.open("r", encoding="utf-8") as f:
                    for line in f:
                        try:
                            rec = json.loads(line)
                            if rec.get("user_id") == user_id:
                                records.append(rec)
                        except json.JSONDecodeError:
                            continue
            except OSError:
                continue
        return records

    def pseudonymize_user(self, user_id: str) -> int:
        """Replace raw ``user_id`` with a stable SHA-256 pseudonym across JSONL audit logs.

        Preserves audit record counts and action/status metadata (including
        ``gdpr_deletion_request`` records) while stripping the raw ``user_id`` PII.
        Rewrites modified files atomically via temporary file + ``os.replace``.
        """
        if not user_id or not self._audit_dir.exists():
            return 0

        pseudo_id = f"erased:{hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:16]}"
        updated_count = 0

        for path in sorted(self._audit_dir.glob(f"{_AUDIT_FILE_PREFIX}_*.jsonl")):
            try:
                raw_lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
            except OSError as exc:
                logger.warning("ComplianceLogger: failed reading %s: %s", path.name, exc)
                continue

            file_changed = False
            new_lines: list[str] = []
            for raw_line in raw_lines:
                stripped = raw_line.strip()
                if not stripped:
                    new_lines.append(raw_line)
                    continue
                try:
                    rec = json.loads(stripped)
                except json.JSONDecodeError:
                    new_lines.append(raw_line)
                    continue
                if isinstance(rec, dict) and rec.get("user_id") == user_id:
                    rec["user_id"] = pseudo_id
                    # Older audit versions stored response previews and raw
                    # errors. Erasure removes those content fields for this
                    # user while preserving event counts and other users.
                    rec.pop("response_preview", None)
                    rec.pop("error", None)
                    new_lines.append(json.dumps(rec, ensure_ascii=False) + "\n")
                    file_changed = True
                    updated_count += 1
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
                os.replace(tmp_path, path)
            except OSError as exc:
                logger.warning("ComplianceLogger: failed rewriting %s: %s", path.name, exc)
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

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
