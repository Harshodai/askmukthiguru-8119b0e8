"""Restore serving fence for personal data (DPDP Art. 17, plan section 26.5.6).

What is real: the fence state, replay markers and the clear-guard live in
Postgres (migration 20261204100000) and are enforced there by a trigger; this
module is the Python side (read, set, record, clear, FastAPI dependency).
What is assumed: the erasure-receipt ledger that was imported into
``memory_deletion_receipts`` after the restore. This module cannot prove that
import was complete or authentic, so clearing requires an operator-attested
``ledger_high_water`` (hosted ledger authenticity remains an open item).

Design rule: every unexpected condition (no client, query error, missing row,
unknown state) is "fenced". Nothing here swallows an error into "serve".
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import redis
from fastapi import Depends, HTTPException, Request
from postgrest.exceptions import APIError as PostgrestAPIError

from app.dependencies import ServiceContainer, get_container_async

logger = logging.getLogger(__name__)

FENCE_TABLE = "restore_serving_fence"
MARKER_TABLE = "restore_replay_markers"
RECEIPT_TABLE = "memory_deletion_receipts"
MIRROR_TABLE = "restore_fence_mirror_receipts"

# Public 503 text: explicit so clients/ops can tell this from an outage.
DETAIL_PENDING = "restore replay pending"
DETAIL_UNREADABLE = "restore replay pending: fence state unreadable"


class RestoreFenceError(RuntimeError):
    """The fence cannot be read, set or cleared safely."""


# Why: the fence and mirror paths talk to PostgREST and Redis only. Naming those
# failure families (instead of ``except Exception``) keeps the exception ratchet
# honest and lets a genuine programming error (AttributeError, etc.) surface.
STORE_ERRORS: tuple[type[BaseException], ...] = (
    RuntimeError,  # base of RestoreFenceError; store wrappers also raise it for unconfirmed writes
    RestoreFenceError,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    redis.RedisError,
    httpx.HTTPError,
    PostgrestAPIError,
)


def _rows(result: Any) -> list[dict[str, Any]]:
    """Normalise a supabase result to a list of rows."""
    rows = getattr(result, "data", None)
    if rows is None:
        raise RestoreFenceError("Supabase result carried no data attribute")
    return [rows] if isinstance(rows, dict) else list(rows)


def _parse_ts(value: Any, field: str) -> datetime:
    """Parse an ISO timestamp strictly; a bad value must not silently compare."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise RestoreFenceError(f"{field} is not an ISO timestamp") from exc
    if parsed.tzinfo is None:
        raise RestoreFenceError(f"{field} must carry a timezone")
    return parsed


def read_fence(client: Any) -> dict[str, Any]:
    """Return the single fence row, or raise (callers treat raise as fenced)."""
    if client is None:
        raise RestoreFenceError("No database client for fence state")
    try:
        rows = _rows(client.table(FENCE_TABLE).select("*").limit(2).execute())
    except RestoreFenceError:
        raise
    except STORE_ERRORS as exc:
        # Re-raised with context, not swallowed: the caller fails closed.
        raise RestoreFenceError(f"Fence state unreadable: {type(exc).__name__}") from exc
    if len(rows) != 1 or rows[0].get("state") not in {"fenced", "clear"}:
        raise RestoreFenceError("Fence table must hold exactly one row with a valid state")
    return rows[0]


def is_serving_allowed(client: Any) -> bool:
    """True only when the fence row is readable and says 'clear'."""
    return read_fence(client)["state"] == "clear"


# --- Automatic fence on restore (privacy review 2026-12-04, finding a) -------
# Why: the fence row lives in Postgres, so a snapshot taken while 'clear'
# restores as 'clear' and would serve erased data until an operator remembered
# `restore_fence.py set`. To detect that automatically we mirror the newest
# erasure-receipt time into Redis, which is backed up/restored independently.
# At startup, Redis ahead of Postgres means Postgres was rolled back: fence.
# ponytail: Redis is the external ledger. Ceiling: if Redis is restored from
# an equally old snapshot (or is down at startup) this cannot detect the
# rollback and the runbook `set` step remains the control.
# Also undetectable: a snapshot missing ONLY receipts that are not newer than
# the Redis max (out-of-order commits); the runbook `set` step covers that. A durable
# off-site ledger (object storage) is the upgrade path.
LEDGER_REDIS_KEY = "restore_fence:erasure_ledger_high_water"
# Replay margin before the DB ledger mark; see auto_fence_if_ledger_behind.
_REPLAY_MARGIN = timedelta(minutes=5)


def _ledger_key() -> str:
    """Per-environment Redis key (re-review 2026-12-04).

    Why: environments sharing one Redis must not fence each other, so the key
    carries the Supabase project host. An unset URL still gets a stable key.
    """
    from urllib.parse import urlsplit

    from app.config import settings

    host = urlsplit(str(getattr(settings, "supabase_url", "") or "")).hostname or "unset"
    return f"{LEDGER_REDIS_KEY}:{host}"


# Atomic "set if greater" so concurrent erasures never move the mark backwards.
_SET_IF_GREATER = (
    "local cur = redis.call('GET', KEYS[1]) "
    "if (not cur) or tonumber(cur) < tonumber(ARGV[1]) then "
    "redis.call('SET', KEYS[1], ARGV[1]) end return 1"
)


def _redis(redis_url: str | None) -> Any:
    """Sync Redis client for the ledger mirror; raises when unconfigured."""
    if not redis_url:
        raise RestoreFenceError("No Redis URL for the erasure ledger mirror")
    import redis

    return redis.Redis.from_url(redis_url, socket_timeout=2, socket_connect_timeout=2)


def record_ledger_high_water(redis_url: str | None, deleted_at: datetime) -> None:
    """Advance the external ledger mark to ``deleted_at`` (never backwards)."""
    _redis(redis_url).eval(_SET_IF_GREATER, 1, _ledger_key(), repr(deleted_at.timestamp()))


def mirror_receipt(client: Any, redis_url: str | None, receipt_id: str) -> None:
    """Mirror the persisted receipt timestamp and durably acknowledge that exact row."""
    rows = _rows(
        client.table(MIRROR_TABLE)
        .select("receipt_id,deleted_at,mirrored_at")
        .eq("receipt_id", receipt_id)
        .limit(2)
        .execute()
    )
    if len(rows) != 1:
        raise RestoreFenceError("Receipt mirror state missing or ambiguous")
    row = rows[0]
    if row.get("mirrored_at") is not None:
        return
    record_ledger_high_water(redis_url, _parse_ts(row.get("deleted_at"), "deleted_at"))
    updated = _rows(
        client.table(MIRROR_TABLE)
        .update({"mirrored_at": datetime.now(UTC).isoformat()})
        .eq("receipt_id", receipt_id)
        .is_("mirrored_at", "null")
        .execute()
    )
    if not updated:
        # Concurrent retries may have acknowledged the same immutable row.
        checked = _rows(
            client.table(MIRROR_TABLE)
            .select("mirrored_at")
            .eq("receipt_id", receipt_id)
            .limit(2)
            .execute()
        )
        if len(checked) != 1 or checked[0].get("mirrored_at") is None:
            raise RestoreFenceError("Receipt mirror acknowledgement not confirmed")


def retry_user_mirrors(client: Any, redis_url: str | None, user_id: str) -> None:
    """Retry pending receipts before starting another purge; fail closed on errors."""
    if client is None:
        raise RestoreFenceError("No database client for receipt mirror")
    # PostgREST caps response sizes. A fixed first page could otherwise leave
    # older pending rows behind; successful acknowledgements remove each row
    # from the pending filter, so repeatedly draining the first page is stable.
    while True:
        rows = _rows(
            client.table(MIRROR_TABLE)
            .select("receipt_id")
            .eq("user_id", user_id)
            .is_("mirrored_at", "null")
            .limit(1000)
            .execute()
        )
        if not rows:
            return
        for row in rows:
            mirror_receipt(client, redis_url, str(row["receipt_id"]))


def sweep_pending_mirrors(
    client: Any,
    redis_url: str | None,
    *,
    max_batches: int = 10,
    batch_size: int = 500,
) -> dict[str, Any]:
    """Bounded background sweeper for pending ``restore_fence_mirror_receipts``.

    Drains un-mirrored receipt rows across all users using keyset pagination on
    ``receipt_id`` so a Redis outage during an individual erasure does not leave
    pending mirror rows orphaned if the user never issues another purge.
    """
    if client is None:
        raise RestoreFenceError("No database client for receipt mirror")
    if batch_size < 1 or batch_size > 500:
        raise ValueError("batch_size must be between 1 and 500")
    if max_batches < 1:
        raise ValueError("max_batches must be >= 1")

    attempted = 0
    mirrored = 0
    failed = 0
    batches = 0
    cursor: str | None = None
    has_more = False

    while batches < max_batches:
        query = (
            client.table(MIRROR_TABLE)
            .select("receipt_id")
            .is_("mirrored_at", "null")
            .order("receipt_id")
        )
        if cursor is not None:
            query = query.gt("receipt_id", cursor)
        rows = _rows(query.limit(batch_size).execute())
        if not rows:
            has_more = False
            break
        batches += 1
        for row in rows:
            receipt_id = str(row["receipt_id"])
            attempted += 1
            try:
                mirror_receipt(client, redis_url, receipt_id)
                mirrored += 1
            except STORE_ERRORS as exc:
                failed += 1
                logger.warning(
                    "Restore mirror sweep stopped on %s after %d mirrored",
                    type(exc).__name__,
                    mirrored,
                )
                return {
                    "attempted": attempted,
                    "mirrored": mirrored,
                    "failed": failed,
                    "batches": batches,
                    "has_more": True,
                }
        next_cursor = str(rows[-1]["receipt_id"])
        if cursor is not None and next_cursor <= cursor:
            raise RestoreFenceError("Restore mirror sweep cursor did not advance")
        cursor = next_cursor
        if len(rows) < batch_size:
            has_more = False
            break
    else:
        peek = _rows(
            client.table(MIRROR_TABLE)
            .select("receipt_id")
            .is_("mirrored_at", "null")
            .gt("receipt_id", cursor)
            .order("receipt_id")
            .limit(1)
            .execute()
        )
        has_more = bool(peek)

    return {
        "attempted": attempted,
        "mirrored": mirrored,
        "failed": failed,
        "batches": batches,
        "has_more": has_more,
    }


class RestoreMirrorSweeper:
    """Periodic bounded sweeper that schedules ``sweep_pending_mirrors``."""

    def __init__(
        self,
        client_getter: Callable[[], Any],
        redis_url_getter: Callable[[], str | None],
        *,
        interval_seconds: float = 300.0,
        max_batches: int = 10,
        batch_size: int = 500,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be > 0")
        if batch_size < 1 or batch_size > 500:
            raise ValueError("batch_size must be between 1 and 500")
        if max_batches < 1:
            raise ValueError("max_batches must be >= 1")
        self._client_getter = client_getter
        self._redis_url_getter = redis_url_getter
        self._interval_seconds = interval_seconds
        self._max_batches = max_batches
        self._batch_size = batch_size
        self._stop_event: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None

    async def run_once(self) -> dict[str, Any] | None:
        client = self._client_getter()
        redis_url = self._redis_url_getter()
        if client is None or not redis_url:
            return None
        try:
            return await asyncio.to_thread(
                sweep_pending_mirrors,
                client,
                redis_url,
                max_batches=self._max_batches,
                batch_size=self._batch_size,
            )
        except STORE_ERRORS as exc:
            logger.warning("Restore mirror sweeper pass failed (%s)", type(exc).__name__)
            return None

    async def _loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval_seconds)
            except TimeoutError:
                continue

    def start(self) -> asyncio.Task[None] | None:
        if self._task is not None and not self._task.done():
            return self._task
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="restore_mirror_sweeper")
        return self._task

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            if not self._task.done():
                self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


def _external_ledger_mark(redis_url: str | None) -> float | None:
    raw = _redis(redis_url).get(_ledger_key())
    return None if raw is None else float(raw)


def _db_ledger_mark(client: Any) -> datetime | None:
    """The DB's monotonic ledger mark (fence row column, trigger-maintained).

    Why not max(receipts.deleted_at): receipts are deleted by account erasure
    (ON DELETE CASCADE), so that max can move backwards on a healthy database
    and would falsely look like a restore (re-review 2026-12-04, blocker).
    """
    value = read_fence(client).get("ledger_last_receipt_at")
    return _parse_ts(value, "ledger_last_receipt_at") if value else None


def _db_behind_external(client: Any, redis_url: str | None) -> tuple[bool, datetime | None]:
    """(behind?, db_mark). 1 µs tolerance: both sides hold the same stored value,
    so anything larger could hide a receipt missing just after the DB mark."""
    external = _external_ledger_mark(redis_url)
    db_mark = _db_ledger_mark(client)
    if external is None:
        return False, db_mark
    return (db_mark is None or db_mark.timestamp() < external - 0.000001), db_mark


def auto_fence_if_ledger_behind(client: Any, redis_url: str | None) -> str:
    """Startup check. Returns 'fenced', 'consistent', 'no_external_ledger'.

    Raises RestoreFenceError when either side is unreadable; the caller logs
    that loudly (it cannot be proven safe, but failing startup would also take
    down crisis help, so the per-request fence stays the enforcement point).
    """
    if _external_ledger_mark(redis_url) is None:
        return "no_external_ledger"
    behind, db_mark = _db_behind_external(client, redis_url)
    if not behind:
        return "consistent"
    # Window starts BEFORE the DB's own mark (third review 2026-12-04, HIGH):
    # deleted_at is the receipt transaction's START time, so commit order can
    # differ from timestamp order and a receipt older than the mark may still
    # be missing from the snapshot. Replaying a margin of already-applied
    # receipts is the safe direction: it re-erases (possibly wiping memory a
    # user built inside the margin) rather than resurrect erased data.
    # ponytail: fixed 5-minute margin, must exceed the longest receipt
    # transaction; per-receipt-id reconciliation is the upgrade path.
    base = db_mark or datetime.fromtimestamp(0, tz=UTC)
    set_fence(
        client,
        snapshot_watermark=base - _REPLAY_MARGIN,
        reason="auto: restored erasure ledger is behind the external high-water mark",
    )
    return "fenced"


async def personal_memory_allowed(container: Any) -> bool:
    """Chat-path gate: may this turn read or write durable personal memory?

    Why: chat itself stays open during a restore (teacher evidence and crisis
    help must keep working), but recalling or persisting a seeker's memory or
    profile could resurrect data erased after the snapshot (privacy review
    2026-12-04). Fails closed: an unreadable fence means "no personal memory"
    for this turn, which degrades personalisation, never safety.
    """
    try:
        return await asyncio.to_thread(
            is_serving_allowed, getattr(container, "supabase_client", None)
        )
    except Exception as exc:
        logger.warning(
            "Restore fence unreadable; skipping personal memory (%s)", type(exc).__name__
        )
        return False


def set_fence(client: Any, *, snapshot_watermark: datetime, reason: str) -> None:
    """Close the fence. Ops runs this as part of the restore, before the API starts.

    Re-fencing an already-fenced DB keeps the EARLIER watermark: moving it
    later would silently drop receipts from the must-replay window.
    """
    if not reason.strip():
        raise RestoreFenceError("A fence reason is required")
    _parse_ts(snapshot_watermark.isoformat(), "snapshot_watermark")
    current = read_fence(client)
    watermark = snapshot_watermark
    if current["state"] == "fenced" and current.get("snapshot_watermark"):
        existing = _parse_ts(current["snapshot_watermark"], "snapshot_watermark")
        watermark = min(existing, snapshot_watermark)
    client.table(FENCE_TABLE).update(
        {
            "state": "fenced",
            "snapshot_watermark": watermark.isoformat(),
            "ledger_high_water": None,
            "reason": reason,
            "fenced_at": datetime.now(watermark.tzinfo).isoformat(),
            "cleared_at": None,
        }
    ).eq("singleton", True).execute()
    if read_fence(client)["state"] != "fenced":
        raise RestoreFenceError("Fence did not close after set_fence")


def _page_ids(query_factory: Any, column: str) -> set[str]:
    """Read every ID even when PostgREST returns fewer rows than requested."""
    ids: set[str] = set()
    cursor = None
    while True:
        query = query_factory().order(column).limit(500)
        if cursor is not None:
            query = query.gt(column, cursor)
        rows = _rows(query.execute())
        if not rows:
            return ids
        page = [str(row[column]) for row in rows]
        if (cursor is not None and page[0] <= cursor) or any(
            left >= right for left, right in zip(page, page[1:], strict=False)
        ):
            raise RestoreFenceError("Restore replay ID cursor did not advance")
        ids.update(page)
        cursor = page[-1]


def _window_receipt_ids(client: Any, watermark: datetime) -> set[str]:
    return _page_ids(
        lambda: client.table(RECEIPT_TABLE).select("id").gte("deleted_at", watermark.isoformat()),
        "id",
    )


def receipt_inventory_digest(receipt_ids: set[str]) -> str:
    """Fingerprint a receipt inventory independently of query or import order."""
    return hashlib.sha256("\n".join(sorted(receipt_ids)).encode("utf-8")).hexdigest()


def pending_receipts(client: Any) -> list[str]:
    """Receipt ids at/after the watermark with no verified replay marker."""
    fence = read_fence(client)
    if fence["state"] != "fenced":
        return []
    watermark = _parse_ts(fence["snapshot_watermark"], "snapshot_watermark")
    receipts = _window_receipt_ids(client, watermark)
    marked = _page_ids(lambda: client.table(MARKER_TABLE).select("receipt_id"), "receipt_id")
    return sorted(receipts - marked)


def record_verified_replay(
    client: Any, receipt_id: str, verification: dict[str, Any], *, fenced_at: str | None = None
) -> None:
    """Record a marker, but only for a replay that the erasure core completed cleanly.

    ``verification`` is the erasure core's own result; anything but
    status=='completed' with no failures is refused so a half-replay can never
    count toward clearing the fence.
    """
    if verification.get("status") != "completed" or verification.get("failures") != []:
        raise RestoreFenceError("Replay is not verified: erasure core reported failures")
    if fenced_at is not None:
        verification = {**verification, "fenced_at": fenced_at}
    client.table(MARKER_TABLE).insert(
        {"receipt_id": receipt_id, "verification": verification}
    ).execute()


def clear_fence(
    client: Any,
    *,
    ledger_high_water: datetime,
    redis_url: str | None = None,
    expected_receipt_digest: str | None = None,
) -> None:
    """Open the fence once every receipt in the window has a verified marker.

    The Python pre-check gives a precise error; the DB trigger is the actual
    enforcement and also rejects a racing receipt appended after this check.
    """
    # Re-review 2026-12-04: never clear while the imported ledger is still
    # behind the external mark (the import has not caught up). Ops passes the
    # Redis URL; callers without Redis (disposable fixtures) skip this check.
    if redis_url and _db_behind_external(client, redis_url)[0]:
        raise RestoreFenceError("Imported erasure ledger is behind the external high-water mark")
    missing = pending_receipts(client)
    if missing:
        raise RestoreFenceError(f"{len(missing)} erasure receipt(s) not replayed and verified")
    if expected_receipt_digest is not None:
        active_fence = read_fence(client)
        watermark = _parse_ts(active_fence.get("snapshot_watermark"), "snapshot_watermark")
        if (
            receipt_inventory_digest(_window_receipt_ids(client, watermark))
            != expected_receipt_digest
        ):
            raise RestoreFenceError("Imported receipt inventory differs from the preserved ledger")
    update = {"state": "clear", "ledger_high_water": ledger_high_water.isoformat()}
    if expected_receipt_digest is not None:
        update["receipt_inventory_sha256"] = expected_receipt_digest
    client.table(FENCE_TABLE).update(update).eq("singleton", True).execute()
    if read_fence(client)["state"] != "clear":
        raise RestoreFenceError("Fence did not clear")


# Why a route-suffix + body check and not a method rule: withdrawing consent
# (DPDP) must always be possible and only reduces processing, but the same
# route with granted=true widens processing and must stay fenced.
_CONSENT_ROUTE_SUFFIX = "/memory/consent"
# POST routes whose only effect is deleting the caller's own data (see the
# erasure exemption in require_restore_replay_complete). Keep this list exact.
_ERASURE_POST_ROUTE_SUFFIXES = ("/memory/forget",)


async def _is_consent_revocation(request: Request) -> bool:
    """True only for POST /memory/consent whose JSON body says granted is exactly false."""
    if request.method != "POST":
        return False
    route = request.scope.get("route")
    if not str(getattr(route, "path", "")).endswith(_CONSENT_ROUTE_SUFFIX):
        return False
    try:
        # Starlette caches the body, so FastAPI can still parse it afterwards.
        body = await request.json()
    except (ValueError, RuntimeError):
        # ValueError covers JSONDecodeError/UnicodeDecodeError; RuntimeError is
        # Starlette's "stream consumed" case.
        # Unparseable body is not provably a revocation: stay fenced (the
        # route itself will answer 422 once the fence is open).
        return False
    return isinstance(body, dict) and body.get("granted") is False


async def require_restore_replay_complete(
    request: Request, container: ServiceContainer = Depends(get_container_async)
) -> None:
    """FastAPI dependency for personal-data routes: 503 until replay is verified.

    DELETE and consent revocation are exempt on purpose: both only reduce
    processing and never serve personal data, and the replay itself must not be
    blockable by the fence. Teacher
    evidence and crisis routes simply do not use this dependency.
    """
    if request.method == "DELETE":
        return
    # Erasure must never be blocked (DPDP Art. 17; privacy review 2026-12-04):
    # POST /memory/forget only deletes one memory and returns a bare status, so
    # it is exempt exactly like DELETE. Matched on the route path suffix.
    if request.method == "POST" and str(getattr(request.scope.get("route"), "path", "")).endswith(
        _ERASURE_POST_ROUTE_SUFFIXES
    ):
        return
    # Consent withdrawal is exempt (see _is_consent_revocation); grants and reads are not.
    if await _is_consent_revocation(request):
        return
    try:
        allowed = await asyncio.to_thread(
            is_serving_allowed, getattr(container, "supabase_client", None)
        )
    except Exception:
        # Fail closed: an unreadable fence is treated exactly like a closed one.
        logger.exception("Restore fence unreadable; refusing personal-data serving")
        raise HTTPException(
            status_code=503, detail=DETAIL_UNREADABLE, headers={"Retry-After": "30"}
        ) from None
    if not allowed:
        raise HTTPException(status_code=503, detail=DETAIL_PENDING, headers={"Retry-After": "30"})
