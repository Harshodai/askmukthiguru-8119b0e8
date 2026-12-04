"""Export only currently authorized evidence from a saved research dossier."""

from urllib.parse import urlsplit

from services.editorial.editorial_service import EditorialDossier


def export_research_dossier(dossier: EditorialDossier, resolve) -> dict:
    if not dossier.evidence_items or dossier.lane_errors:
        raise ValueError("Dossier is incomplete; rerun research before export")
    ids = [item.evidence_id for item in dossier.evidence_items]
    if len(ids) != len(set(ids)):
        raise ValueError("Dossier has duplicate evidence")
    current = resolve(ids)
    if set(current) != set(ids):
        raise ValueError("Dossier evidence is no longer available")
    citations = []
    fields = (
        "evidence_id",
        "source_id",
        "source_type",
        "source_title",
        "source_url",
        "source_version",
        "content_hash",
        "text",
        "teacher_id",
        "speaker_label",
        "speaker_verified",
        "start_time",
        "end_time",
        "page_number",
        "chapter",
        "language",
    )
    for saved in dossier.evidence_items:
        now = current[saved.evidence_id]
        if any(getattr(saved, field) != getattr(now, field) for field in fields):
            raise ValueError("Dossier evidence changed; rerun research before export")
        url = urlsplit(now.source_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("Dossier contains an unsafe source URL")
        citations.append(now.model_dump(mode="json", include=set(fields) - {"text"}))
    conflicts = [
        {"evidence_a": edge["evidence_a"], "evidence_b": edge["evidence_b"]}
        for edge in dossier.potential_conflicts
        if edge.get("evidence_a") in current and edge.get("evidence_b") in current
    ]
    return {
        "format": "research-dossier-v1",
        "dossier_id": dossier.dossier_id,
        "topic": dossier.topic,
        "created_at": dossier.created_at.isoformat(),
        "evidence": citations,
        "potential_conflicts": conflicts,
        "notice": "Saved research snapshot; source eligibility was checked at export time.",
    }
