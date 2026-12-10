"""P1-8 / P2-27 / P2-29: rights register read failures must not stamp 'unverified' silently."""

import json
import os

import pytest

from services.qdrant import indexer


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch):
    monkeypatch.setattr(indexer, "_RIGHTS_REGISTER_CACHE", None)


def _point_loader_at(monkeypatch, tmp_path, text):
    manifest = (
        tmp_path / "audits" / "evidence" / "public_release_phase4_rights_manifest_2026-10-22.json"
    )
    manifest.parent.mkdir(parents=True)
    manifest.write_text(text, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return manifest


def test_unreadable_manifest_raises_instead_of_stamping_unverified(monkeypatch, tmp_path):
    _point_loader_at(monkeypatch, tmp_path, "{not json")
    with pytest.raises(indexer.RightsRegisterUnavailable):
        indexer.resolve_source_rights_status("https://youtu.be/abc", "abc")
    # nothing cached from the failure
    assert indexer._RIGHTS_REGISTER_CACHE is None


def test_cache_follows_manifest_mtime(monkeypatch, tmp_path):
    manifest = _point_loader_at(monkeypatch, tmp_path, json.dumps({"assets": []}))
    assert indexer.resolve_source_rights_status("", "vid1") == "unverified"

    manifest.write_text(
        json.dumps({"assets": [{"video_id": "vid1", "rights_status": "cleared"}]}),
        encoding="utf-8",
    )
    st = manifest.stat()
    os.utime(manifest, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert indexer.resolve_source_rights_status("", "vid1") == "licensed"


def test_supplemental_manifest_composes_with_pinned_register(monkeypatch, tmp_path):
    manifest = _point_loader_at(
        monkeypatch,
        tmp_path,
        json.dumps(
            {"assets": [{"video_id": "pinned_1", "rights_status": "confirmed_channel_owner"}]}
        ),
    )
    sup = manifest.parent / "supplemental_youtube_rights_manifest_2026-12-09.json"
    sup.write_text(
        json.dumps(
            {
                "schema": "first-person-supplemental-rights-manifest-v1",
                "base_manifest": "audits/evidence/public_release_phase4_rights_manifest_2026-10-22.json",
                "source_signoff_csv": "docs/reviews/2026-12-09-new-youtube-rights-signoff.csv",
                "asset_count": 2,
                "assets": [
                    {
                        "video_id": "sup_approved",
                        "rights_status": "confirmed_channel_owner",
                        "owner_review_status": "owner_confirmed_2026_12_09",
                    },
                    {
                        "video_id": "sup_pending",
                        "rights_status": "unverified",
                        "owner_review_status": "pending_owner_review",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    assert indexer.resolve_source_rights_status("", "pinned_1") == "licensed"
    assert indexer.resolve_source_rights_status("", "sup_approved") == "licensed"
    assert indexer.resolve_source_rights_status("", "sup_pending") == "unverified"


def test_unapproved_adjacent_manifest_cannot_grant_rights(monkeypatch, tmp_path):
    _point_loader_at(
        monkeypatch,
        tmp_path,
        json.dumps({"assets": []}),
    )
    rogue = tmp_path / "audits" / "evidence" / "supplemental_rogue_rights_manifest.json"
    rogue.write_text(
        json.dumps({"assets": [{"video_id": "rogue", "rights_status": "cleared"}]}),
        encoding="utf-8",
    )
    assert indexer.resolve_source_rights_status("", "rogue") == "unverified"


def test_supplemental_manifest_provenance_is_required(monkeypatch, tmp_path):
    manifest = _point_loader_at(
        monkeypatch,
        tmp_path,
        json.dumps({"assets": []}),
    )
    sup = manifest.parent / "supplemental_youtube_rights_manifest_2026-12-09.json"
    sup.write_text(json.dumps({"assets": []}), encoding="utf-8")
    with pytest.raises(indexer.RightsRegisterUnavailable):
        indexer.resolve_source_rights_status("", "any_video")
