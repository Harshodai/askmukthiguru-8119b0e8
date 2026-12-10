"""V10: short-lived HMAC-signed download links for editorial render artifacts.

Real: the mint/verify code in app.api.editorial and a real file under tmp media root.
Fixture-backed: the media store (Mock) -- state/grant checks are the store's own, covered elsewhere.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.api import editorial


@pytest.fixture
def env(monkeypatch, tmp_path: Path):
    project_id, job_id = uuid4(), uuid4()
    video = tmp_path / "v.mp4"
    video.write_bytes(b"mp4")
    store = Mock()
    store.get_job.return_value = {"state": "completed"}
    store.authorized_artifact.return_value = video
    monkeypatch.setattr(editorial, "_media_store", lambda container: store)
    monkeypatch.setattr(editorial.TenantContext, "get", lambda: "tenant-a")
    monkeypatch.setattr(editorial.settings, "editorial_media_link_secret", "s3cret", raising=False)
    monkeypatch.setattr(editorial.settings, "editorial_media_link_ttl_s", 900, raising=False)
    monkeypatch.setattr(editorial, "editorial_serving_root", lambda: tmp_path)
    return project_id, job_id, store, video


def _params(url: str) -> dict[str, str]:
    from urllib.parse import parse_qsl, urlsplit

    return dict(parse_qsl(urlsplit(url).query))


async def _mint(project_id, job_id, kind="artifact"):
    out = await editorial.mint_editorial_render_link(project_id, job_id, kind, {}, Mock())
    return _params(out["url"]), out


async def _fetch(job_id, p):
    return await editorial.download_signed_editorial_render(
        job_id,
        project=p["project"],
        tenant=p["tenant"],
        kind=p["kind"],
        exp=int(p["exp"]),
        sig=p["sig"],
        container=Mock(),
    )


@pytest.mark.asyncio
async def test_valid_link_serves_file(env):
    project_id, job_id, store, video = env
    p, out = await _mint(project_id, job_id)
    assert "expires_at" in out
    resp = await _fetch(job_id, p)
    assert Path(resp.path) == video
    store.get_job.assert_called_with(str(project_id), "tenant-a", str(job_id))


@pytest.mark.asyncio
async def test_expired_link_is_410(env):
    project_id, job_id, *_ = env
    p, _ = await _mint(project_id, job_id)
    p["exp"] = str(int(time.time()) - 1)
    # exp is signed, so an honestly-expired link needs a genuinely old signature.
    p["sig"] = editorial._link_sig(p["project"], p["tenant"], str(job_id), p["kind"], int(p["exp"]))
    with pytest.raises(HTTPException) as e:
        await _fetch(job_id, p)
    assert e.value.status_code == 410


@pytest.mark.asyncio
async def test_tampered_signature_is_403(env):
    project_id, job_id, *_ = env
    p, _ = await _mint(project_id, job_id)
    p["sig"] = "0" * len(p["sig"])
    with pytest.raises(HTTPException) as e:
        await _fetch(job_id, p)
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_tampered_expiry_is_403(env):
    project_id, job_id, *_ = env
    p, _ = await _mint(project_id, job_id)
    p["exp"] = str(int(p["exp"]) + 10_000)
    with pytest.raises(HTTPException) as e:
        await _fetch(job_id, p)
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_link_for_other_job_is_403(env):
    project_id, job_id, *_ = env
    p, _ = await _mint(project_id, job_id)
    with pytest.raises(HTTPException) as e:
        await _fetch(uuid4(), p)
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_empty_secret_mint_is_503_and_verify_refuses(env, monkeypatch):
    project_id, job_id, *_ = env
    p, _ = await _mint(project_id, job_id)
    monkeypatch.setattr(editorial.settings, "editorial_media_link_secret", "")
    with pytest.raises(HTTPException) as e:
        await editorial.mint_editorial_render_link(project_id, job_id, "artifact", {}, Mock())
    assert e.value.status_code == 503
    with pytest.raises(HTTPException) as e:
        await _fetch(job_id, p)
    assert e.value.status_code == 503


@pytest.mark.asyncio
async def test_mint_unknown_job_is_404(env):
    project_id, job_id, store, _ = env
    store.get_job.return_value = None
    with pytest.raises(HTTPException) as e:
        await editorial.mint_editorial_render_link(project_id, job_id, "artifact", {}, Mock())
    assert e.value.status_code == 404
