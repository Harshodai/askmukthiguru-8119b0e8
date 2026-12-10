"""Section 13.3 Knowledge Archive and Rights Governance service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from services.evidence_governance import EvidenceGovernanceStore

ALLOWED_USE_KEYS = ("serve", "quote", "render", "export", "publish")
VALID_RIGHTS_STATUSES = frozenset({"unverified", "licensed", "quarantined", "revoked"})


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        return None


def derive_allowed_uses(
    *,
    rights_status: str | None,
    withdrawn_at: str | None,
    expires_at: str | None,
    verified_speaker_count: int,
    total_evidence_count: int,
    explicit_allowed_uses: dict[str, Any] | None = None,
) -> dict[str, bool]:
    """Fail-closed determination of which downstream uses are safe for a source release."""
    closed = {k: False for k in ALLOWED_USE_KEYS}
    if withdrawn_at or rights_status != "licensed":
        return closed
    exp = _parse_iso_dt(expires_at)
    if exp is not None and exp <= datetime.now(UTC):
        return closed

    base = {
        "serve": True,
        "quote": True,
        "render": total_evidence_count > 0 and verified_speaker_count == total_evidence_count,
        "export": True,
        "publish": total_evidence_count > 0 and verified_speaker_count == total_evidence_count,
    }
    if isinstance(explicit_allowed_uses, dict):
        for k in ALLOWED_USE_KEYS:
            if k in explicit_allowed_uses:
                base[k] = bool(explicit_allowed_uses[k])

    # Speaker verification is mandatory for audio/video rendering and publication.
    if total_evidence_count <= 0 or verified_speaker_count < total_evidence_count:
        base["render"] = False
        base["publish"] = False
    return base


class KnowledgeArchiveGovernanceService:
    """Read/write orchestration for the Section 13.3 Knowledge Archive & Rights Governance view."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def _releases(self, *, corpus_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        q = self._client.table("source_releases").select("*")
        if corpus_id:
            q = q.eq("corpus_id", corpus_id)
        return list(q.order("created_at", desc=True).limit(limit).execute().data or [])

    def _evidence_for_releases(self, release_ids: list[str]) -> list[dict[str, Any]]:
        if not release_ids:
            return []
        return list(
            self._client.table("canonical_evidence")
            .select(
                "evidence_id,release_id,source_id,source_type,source_title,teacher_id,"
                "speaker_verified,verification_status,rights_status,transcription_confidence,"
                "chunker_version,content_hash,created_at"
            )
            .in_("release_id", release_ids)
            .execute()
            .data
            or []
        )

    def _outbox_for_releases(self, release_ids: list[str]) -> list[dict[str, Any]]:
        if not release_ids:
            return []
        return list(
            self._client.table("corpus_sync_outbox")
            .select(
                "id,release_id,evidence_id,target_store,status,retry_count,last_error,created_at"
            )
            .in_("release_id", release_ids)
            .execute()
            .data
            or []
        )

    def list_inventory(
        self,
        *,
        corpus_id: str | None = None,
        rights_filter: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        releases = self._releases(corpus_id=corpus_id, limit=max(limit * 3, 200))
        by_identity: dict[str, list[dict[str, Any]]] = {}
        for rel in releases:
            ident = str(rel.get("source_identity") or "")
            if ident:
                by_identity.setdefault(ident, []).append(rel)

        release_ids = [str(r["id"]) for r in releases if r.get("id")]
        ev_rows = self._evidence_for_releases(release_ids)
        ev_ids = [str(e["evidence_id"]) for e in ev_rows if e.get("evidence_id")]
        outbox_rows = self._outbox_for_releases(release_ids)

        corr_rows: list[dict[str, Any]] = []
        rev_rows: list[dict[str, Any]] = []
        if ev_ids:
            corr_rows = list(
                self._client.table("evidence_corrections")
                .select("id,evidence_id,approved")
                .in_("evidence_id", ev_ids)
                .execute()
                .data
                or []
            )
            rev_rows = list(
                self._client.table("evidence_speaker_reviews")
                .select("evidence_id,teacher_id,evidence_ref,reviewed_at")
                .in_("evidence_id", ev_ids)
                .execute()
                .data
                or []
            )

        ev_by_release: dict[str, list[dict[str, Any]]] = {}
        rel_by_ev: dict[str, str] = {}
        for ev in ev_rows:
            rid = str(ev.get("release_id") or "")
            ev_by_release.setdefault(rid, []).append(ev)
            if ev.get("evidence_id"):
                rel_by_ev[str(ev["evidence_id"])] = rid

        corr_by_release: dict[str, int] = {}
        for c in corr_rows:
            rid = rel_by_ev.get(str(c.get("evidence_id") or ""))
            if rid:
                corr_by_release[rid] = corr_by_release.get(rid, 0) + 1

        speaker_rev_by_release: dict[str, int] = {}
        for sr in rev_rows:
            rid = rel_by_ev.get(str(sr.get("evidence_id") or ""))
            if rid:
                speaker_rev_by_release[rid] = speaker_rev_by_release.get(rid, 0) + 1

        outbox_by_release: dict[str, dict[str, int]] = {}
        for ob in outbox_rows:
            rid = str(ob.get("release_id") or "")
            st = str(ob.get("status") or "pending")
            bucket = outbox_by_release.setdefault(
                rid, {"pending": 0, "dead_letter": 0, "completed": 0}
            )
            if st in ("pending", "processing"):
                bucket["pending"] += 1
            elif st == "dead_letter":
                bucket["dead_letter"] += 1
            elif st == "completed":
                bucket["completed"] += 1

        items: list[dict[str, Any]] = []
        now = datetime.now(UTC)
        for ident, versions in sorted(by_identity.items()):
            versions_sorted = sorted(
                versions,
                key=lambda r: (r.get("status") == "active", int(r.get("release_version") or 0)),
                reverse=True,
            )
            head = versions_sorted[0]
            rid = str(head["id"])
            spans = ev_by_release.get(rid, [])
            verified_count = sum(1 for s in spans if s.get("speaker_verified") is True)
            confs = [
                float(s["transcription_confidence"])
                for s in spans
                if isinstance(s.get("transcription_confidence"), (int, float))
            ]
            avg_conf = round(sum(confs) / len(confs), 3) if confs else None
            allowed = derive_allowed_uses(
                rights_status=head.get("rights_status"),
                withdrawn_at=head.get("withdrawn_at"),
                expires_at=head.get("expires_at"),
                verified_speaker_count=verified_count,
                total_evidence_count=len(spans),
                explicit_allowed_uses=head.get("allowed_uses"),
            )
            r_status = str(head.get("rights_status") or "unverified")
            if rights_filter and rights_filter != "all" and r_status != rights_filter:
                continue
            exp_dt = _parse_iso_dt(head.get("expires_at"))
            expiring_soon = bool(exp_dt and 0 <= (exp_dt - now).days <= 30)
            ob_counts = outbox_by_release.get(rid, {"pending": 0, "dead_letter": 0, "completed": 0})
            items.append(
                {
                    "release_id": rid,
                    "corpus_id": head.get("corpus_id"),
                    "source_identity": ident,
                    "source_url": head.get("source_url"),
                    "release_version": head.get("release_version"),
                    "version_count": len(versions_sorted),
                    "status": head.get("status"),
                    "rights_status": r_status,
                    "rights_basis_ref": head.get("rights_basis_ref"),
                    "content_checksum": head.get("content_checksum"),
                    "allowed_uses": allowed,
                    "expires_at": head.get("expires_at"),
                    "review_due_at": head.get("review_due_at"),
                    "expiring_soon": expiring_soon,
                    "withdrawn_at": head.get("withdrawn_at"),
                    "withdrawal_reason": head.get("withdrawal_reason"),
                    "span_count": len(spans),
                    "speaker_verified_count": verified_count,
                    "speaker_review_count": speaker_rev_by_release.get(rid, 0),
                    "avg_transcription_confidence": avg_conf,
                    "correction_count": corr_by_release.get(rid, 0),
                    "pending_outbox": ob_counts["pending"],
                    "dead_letter_outbox": ob_counts["dead_letter"],
                    "created_at": head.get("created_at"),
                }
            )
            if len(items) >= limit:
                break

        summary = {
            "total_sources": len(items),
            "safe_to_serve": sum(1 for i in items if i["allowed_uses"]["serve"]),
            "safe_to_quote": sum(1 for i in items if i["allowed_uses"]["quote"]),
            "safe_to_render": sum(1 for i in items if i["allowed_uses"]["render"]),
            "safe_to_export": sum(1 for i in items if i["allowed_uses"]["export"]),
            "safe_to_publish": sum(1 for i in items if i["allowed_uses"]["publish"]),
            "quarantined_or_revoked": sum(
                1
                for i in items
                if i["rights_status"] in ("quarantined", "revoked") or i["withdrawn_at"]
            ),
            "expiring_soon": sum(1 for i in items if i["expiring_soon"]),
        }
        return {"items": items, "summary": summary}

    def get_source_history(
        self, source_identity: str, *, corpus_id: str | None = None
    ) -> dict[str, Any]:
        q = self._client.table("source_releases").select("*").eq("source_identity", source_identity)
        if corpus_id:
            q = q.eq("corpus_id", corpus_id)
        versions = list(q.order("release_version", desc=True).execute().data or [])
        versions.sort(key=lambda r: int(r.get("release_version") or 0), reverse=True)
        release_ids = [str(v["id"]) for v in versions if v.get("id")]
        ev_rows = self._evidence_for_releases(release_ids)
        ev_ids = [str(e["evidence_id"]) for e in ev_rows if e.get("evidence_id")]
        corrections: list[dict[str, Any]] = []
        speaker_reviews: list[dict[str, Any]] = []
        if ev_ids:
            corrections = list(
                self._client.table("evidence_corrections")
                .select("*")
                .in_("evidence_id", ev_ids)
                .execute()
                .data
                or []
            )
            speaker_reviews = list(
                self._client.table("evidence_speaker_reviews")
                .select("*")
                .in_("evidence_id", ev_ids)
                .execute()
                .data
                or []
            )
        outbox = self._outbox_for_releases(release_ids)
        return {
            "source_identity": source_identity,
            "versions": versions,
            "evidence": ev_rows,
            "corrections": corrections,
            "speaker_reviews": speaker_reviews,
            "outbox": outbox,
        }

    def update_release_rights(
        self,
        release_id: str,
        *,
        rights_status: str,
        rights_basis_ref: str | None,
        allowed_uses: dict[str, bool] | None,
        expires_at: str | None,
        review_due_at: str | None,
    ) -> dict[str, Any]:
        rid = str(UUID(release_id))
        if rights_status not in VALID_RIGHTS_STATUSES:
            raise ValueError(f"Unsupported rights_status: {rights_status}")
        clean_basis = (rights_basis_ref or "").strip() or None
        if rights_status == "licensed" and not clean_basis:
            raise ValueError("rights_basis_ref is required when rights_status='licensed'")

        patch: dict[str, Any] = {
            "rights_status": rights_status,
            "rights_basis_ref": clean_basis,
            "expires_at": expires_at,
            "review_due_at": review_due_at,
        }
        if allowed_uses is not None:
            patch["allowed_uses"] = {k: bool(allowed_uses.get(k, False)) for k in ALLOWED_USE_KEYS}
        elif rights_status != "licensed":
            patch["allowed_uses"] = {k: False for k in ALLOWED_USE_KEYS}

        res = self._client.table("source_releases").update(patch).eq("id", rid).execute()
        rows = getattr(res, "data", None) or []
        if not rows:
            raise KeyError("Source release not found")
        return rows[0]

    def withdraw_release(self, release_id: str, *, reason: str) -> dict[str, Any]:
        rid = str(UUID(release_id))
        clean_reason = reason.strip()
        if not clean_reason:
            raise ValueError("withdrawal reason is required")
        EvidenceGovernanceStore(self._client).withdraw(rid, clean_reason)
        return {"release_id": rid, "status": "withdrawn", "reason": clean_reason}

    def record_correction(
        self,
        evidence_id: str,
        *,
        corrected_text: str,
        reason: str,
        actor_id: str,
        approved: bool = False,
    ) -> dict[str, Any]:
        clean_ev = evidence_id.strip()
        clean_text = corrected_text.strip()
        if not clean_ev or not clean_text:
            raise ValueError("evidence_id and corrected_text are required")
        existing_ev = (
            self._client.table("canonical_evidence")
            .select("evidence_id")
            .eq("evidence_id", clean_ev)
            .limit(1)
            .execute()
            .data
        )
        if not existing_ev:
            raise KeyError("Canonical evidence record not found")
        prior = (
            self._client.table("evidence_corrections")
            .select("correction_version")
            .eq("evidence_id", clean_ev)
            .execute()
            .data
            or []
        )
        next_ver = max((int(r.get("correction_version") or 0) for r in prior), default=0) + 1
        row = {
            "evidence_id": clean_ev,
            "corrected_text": clean_text,
            "reason": reason.strip(),
            "corrected_by": actor_id or None,
            "correction_version": next_ver,
            "approved": bool(approved),
        }
        res = self._client.table("evidence_corrections").insert(row).execute()
        rows = getattr(res, "data", None) or [row]
        return rows[0]

    def record_speaker_review(
        self,
        evidence_id: str,
        *,
        teacher_id: str,
        evidence_ref: str,
        reviewer_id: str,
    ) -> dict[str, Any]:
        clean_ev = evidence_id.strip()
        clean_teacher = teacher_id.strip()
        clean_ref = evidence_ref.strip()
        clean_reviewer = str(UUID(reviewer_id))
        if not clean_ev or not clean_teacher or not clean_ref:
            raise ValueError("evidence_id, teacher_id, and evidence_ref are required")
        payload = {
            "evidence_id": clean_ev,
            "teacher_id": clean_teacher,
            "evidence_ref": clean_ref,
            "reviewer_id": clean_reviewer,
            "reviewed_at": datetime.now(UTC).isoformat(),
        }
        res = (
            self._client.table("evidence_speaker_reviews")
            .upsert(payload, on_conflict="evidence_id")
            .execute()
        )
        rows = getattr(res, "data", None) or [payload]
        return rows[0]

    def get_consistency_and_releases(self, *, corpus_id: str | None = None) -> dict[str, Any]:
        releases = self._releases(corpus_id=corpus_id, limit=500)
        rel_ids = [str(r["id"]) for r in releases if r.get("id")]
        outbox = self._outbox_for_releases(rel_ids)
        rejections = list(
            self._client.table("corpus_gate_rejections")
            .select("*")
            .order("id", desc=True)
            .limit(25)
            .execute()
            .data
            or []
        )
        outbox_by_store: dict[str, dict[str, int]] = {}
        for row in outbox:
            store = str(row.get("target_store") or "unknown")
            st = str(row.get("status") or "pending")
            bucket = outbox_by_store.setdefault(store, {})
            bucket[st] = bucket.get(st, 0) + 1

        releases_by_status: dict[str, int] = {}
        for rel in releases:
            st = "withdrawn" if rel.get("withdrawn_at") else str(rel.get("status") or "pending")
            releases_by_status[st] = releases_by_status.get(st, 0) + 1

        return {
            "outbox_by_store": outbox_by_store,
            "releases_by_status": releases_by_status,
            "recent_rejections": rejections,
        }
