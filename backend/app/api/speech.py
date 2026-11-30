"""Speech-to-text, text-to-speech, and translation routes."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import tempfile
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field

from app.config import settings
from app.core.limiter import limiter
from app.dependencies import ServiceContainer, get_container_async
from app.language_utils import detect_message_lang
from app.sanitization import sanitize_log_input
from app.schemas.compliance_provenance import (
    AIProvenanceManifest,
    ArtifactModality,
    EUComplianceRiskTier,
    OriginType,
    SoftwareAgentDescriptor,
)
from app.security_utils import RedisBackedRateLimiter, is_benchmark_request
from services.auth_service import get_optional_user
from services.sarvam_service import SarvamCloudService
from services.watermarking_service import WatermarkingService
from services.whisper_local_service import is_mlx_whisper_available, transcribe_with_whisper

logger = logging.getLogger(__name__)

_AUDIO_CONTENT_TYPE_SUFFIX: dict[str, str] = {
    "audio/webm": ".webm",
    "audio/mp4": ".mp4",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/ogg": ".ogg",
    "audio/wav": ".wav",
    "audio/wave": ".wav",
    "audio/flac": ".flac",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/aac": ".aac",
}
_ALLOWED_AUDIO_EXTENSIONS = {".webm", ".mp4", ".m4a", ".ogg", ".wav", ".flac", ".mp3", ".aac"}


def _infer_audio_suffix(base_type: str, filename: str | None) -> str:
    """Infer a safe temp-file audio suffix from MIME type or filename."""
    suffix = _AUDIO_CONTENT_TYPE_SUFFIX.get((base_type or "").lower())
    if suffix:
        return suffix
    if filename:
        ext = os.path.splitext(filename)[1].lower()
        if ext in _ALLOWED_AUDIO_EXTENSIONS:
            return ext
    return ".webm"


router = APIRouter(tags=["Speech"])

_STT_RATE_LIMITER = RedisBackedRateLimiter(
    redis_url=settings.redis_url,
    ttl=60.0,
    max_requests=60,
    backoff_base=2.0,
    backoff_multiplier=2.0,
)
_TTS_RATE_LIMITER = RedisBackedRateLimiter(
    redis_url=settings.redis_url,
    ttl=60.0,
    max_requests=60,
    backoff_base=2.0,
    backoff_multiplier=2.0,
)


def _check_speech_rate_limit(
    request: Request,
    limiter_instance: RedisBackedRateLimiter,
    endpoint: str,
    user: dict | None = None,
) -> None:
    if is_benchmark_request(request):
        return
    client_ip = request.client.host if request.client else "unknown"
    user_id = user.get("id") if user and not user.get("is_anonymous") else None
    entity_id = user_id if user_id and user_id != "anonymous" else client_ip
    allowed, retry_after = limiter_instance.is_allowed(f"speech:{endpoint}:{entity_id}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Speech rate limit exceeded. Please try again later.",
            headers={"Retry-After": str(int(retry_after or 60))},
        )


class SpeechTTSRequest(BaseModel):
    text: str = Field(..., max_length=5000)
    target_language_code: str
    speaker: Optional[str] = None


@router.post("/speech/stt")
async def speech_to_text_endpoint(
    request: Request,
    file: Optional[UploadFile] = File(None),
    audio: Optional[UploadFile] = File(None),
    language_code: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    model: str = Form("saaras:v3"),
    user: Optional[dict] = Depends(get_optional_user),
    container: ServiceContainer = Depends(get_container_async),
):
    """
    Transcribe uploaded audio file using Sarvam Cloud STT or fallback to local Whisper.
    """
    _check_speech_rate_limit(request, _STT_RATE_LIMITER, "stt", user)
    upload_file = file or audio
    if not upload_file:
        raise HTTPException(status_code=422, detail="No audio content provided.")

    resolved_lang = None
    if isinstance(language_code, str) and language_code.strip():
        resolved_lang = language_code.strip()
    elif isinstance(language, str) and language.strip():
        resolved_lang = language.strip()

    MAX_AUDIO_BYTES = 25 * 1024 * 1024
    ALLOWED_AUDIO_TYPES = {
        "audio/webm",
        "audio/wav",
        "audio/wave",
        "audio/mp3",
        "audio/mpeg",
        "audio/ogg",
        "audio/aac",
        "audio/flac",
        "audio/x-m4a",
        "audio/m4a",
        "audio/mp4",
    }

    # P1-BE-8: the cap MUST be enforced before any decode/transcribe work.
    # Order matters here:
    #   1. declared size check (fast reject, no body read)
    #   2. content-type check
    #   3. bounded read of MAX_AUDIO_BYTES + 1 bytes
    #   4. post-read size check -> 413
    #   5. only then hand bytes to Sarvam/Whisper
    # If the read happened first, a hostile 30MB upload would be fully
    # buffered into memory before being rejected — the very DoS this cap
    # exists to prevent.
    if upload_file.size and upload_file.size > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio file too large. Maximum size is 25MB.")
    base_type = (upload_file.content_type or "").split(";")[0].strip().lower()
    if not base_type or base_type not in ALLOWED_AUDIO_TYPES:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported audio format. Supported: {', '.join(sorted(ALLOWED_AUDIO_TYPES))}",
        )

    content = await upload_file.read(MAX_AUDIO_BYTES + 1)
    if not content:
        raise HTTPException(status_code=422, detail="No audio content provided.")
    if len(content) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio file too large. Maximum size is 25MB.")

    api_key = settings.sarvam_api_key

    if api_key and not api_key.startswith("sk_dummy") and len(api_key) > 10:
        try:
            logger.info("Calling Sarvam STT Cloud API...")
            headers = {
                "api-subscription-key": api_key,
            }
            files = {
                # Sarvam rejects parameters such as ";codecs=opus", which browsers always add.
                "file": (upload_file.filename or "audio.webm", content, base_type)
            }
            data = {"model": model}
            if resolved_lang:
                data["language_code"] = resolved_lang

            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    "https://api.sarvam.ai/speech-to-text", headers=headers, files=files, data=data
                )
                if resp.status_code == 200:
                    result = resp.json()
                    transcript = result.get("transcript", "")
                    detected_lang = result.get("language_code", resolved_lang or "en-IN")
                    logger.info(
                        f"Sarvam STT returned transcript: {sanitize_log_input(transcript)} (lang: {sanitize_log_input(str(detected_lang))})"
                    )
                    return {
                        "transcript": transcript,
                        "text": transcript,
                        "language_code": detected_lang,
                    }
                else:
                    logger.error(
                        f"Sarvam STT failed with status {resp.status_code}: {sanitize_log_input(resp.text)}"
                    )
        except Exception as e:
            logger.error(f"Error calling Sarvam STT: {e}")

    # Fallback to local Whisper
    try:
        logger.info("Falling back to local Whisper STT...")
        suffix = _infer_audio_suffix(base_type, upload_file.filename)
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp_file:
            tmp_file.write(content)
            tmp_path = tmp_file.name

        try:
            whisper_lang = "en"
            if resolved_lang:
                whisper_lang = resolved_lang.split("-")[0].lower()

            transcript = transcribe_with_whisper(
                video_id="browser_recording", audio_path=tmp_path, language=whisper_lang
            )

            if transcript:
                detected_lang = resolved_lang or "en-IN"
                msg_lang = detect_message_lang(transcript)
                if msg_lang and msg_lang not in ("en", "non_en"):
                    # Sarvam's canonical Odia tag is "od-IN", not "or-IN" —
                    # detect_message_lang uses ISO 639-1 "or" for Oriya script.
                    detected_lang = "od-IN" if msg_lang == "or" else f"{msg_lang}-IN"

                return {
                    "transcript": transcript,
                    "text": transcript,
                    "language_code": detected_lang,
                }
            if not is_mlx_whisper_available():
                raise HTTPException(
                    status_code=503,
                    detail="Speech transcription service unavailable (configure SARVAM_API_KEY)",
                )
            raise RuntimeError("Whisper returned empty transcript")
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
    except HTTPException:
        raise
    except (OSError, RuntimeError, ValueError, TypeError, ImportError) as e:
        logger.error(f"Local Whisper fallback failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Speech transcription failed. Please try again."
        )


@router.post("/speech/tts")
async def text_to_speech_endpoint(
    request: Request,
    req: SpeechTTSRequest,
    user: Optional[dict] = Depends(get_optional_user),
    container: ServiceContainer = Depends(get_container_async),
):
    """
    Generate speech from text using Sarvam Cloud TTS.
    """
    _check_speech_rate_limit(request, _TTS_RATE_LIMITER, "tts", user)
    api_key = settings.sarvam_api_key
    if not api_key or api_key.startswith("sk_dummy") or len(api_key) <= 10:
        raise HTTPException(status_code=503, detail="tts_provider_unconfigured")

    lang = req.target_language_code
    if "-" not in lang:
        mapping = {
            "en": "en-IN",
            "hi": "hi-IN",
            "bn": "bn-IN",
            "te": "te-IN",
            "mr": "mr-IN",
            "ta": "ta-IN",
            "ur": "ur-IN",
            "gu": "gu-IN",
            "kn": "kn-IN",
            "ml": "ml-IN",
            "or": "or-IN",
            "pa": "pa-IN",
            "as": "as-IN",
            "mai": "mai-IN",
            "sa": "sa-IN",
            "ks": "ks-IN",
            "ne": "ne-NP",
            "sd": "sd-IN",
            "kok": "kok-IN",
            "doi": "doi-IN",
            "mni": "mni-IN",
            "sat": "sat-IN",
            "brx": "brx-IN",
        }
        lang = mapping.get(lang.lower(), f"{lang.lower()}-IN")

    speaker = req.speaker or "shubh"

    url = "https://api.sarvam.ai/text-to-speech"
    headers = {"api-subscription-key": api_key, "Content-Type": "application/json"}
    payload = {
        "inputs": [req.text],
        "target_language_code": lang,
        "speaker": speaker,
        "model": "bulbul:v3",
    }

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                audios = data.get("audios", [])
                if audios:
                    raw_audio_b64 = audios[0]
                    raw_audio_bytes = base64.b64decode(raw_audio_b64)

                    user_id = user.get("id") if user else None
                    user_id_hash = (
                        f"sha256:{hashlib.sha256(str(user_id).encode('utf-8')).hexdigest()}"
                        if user_id
                        else None
                    )

                    manifest = AIProvenanceManifest(
                        modality=ArtifactModality.SYNTHETIC_AUDIO,
                        origin_type=OriginType.AI_GENERATED,
                        risk_tier=EUComplianceRiskTier.TRANSPARENCY_ART50,
                        agent=SoftwareAgentDescriptor(
                            agent_id="sarvam-bulbul-v3",
                            name="Sarvam Bulbul TTS",
                            version="3.0",
                            model_name="bulbul:v3",
                            provider="sarvam",
                            role="Synthetic Audio Synthesizer",
                        ),
                        content_hash=f"sha256:{hashlib.sha256(raw_audio_bytes).hexdigest()}",
                        disclosure_statement=(
                            "This audio was synthetically generated by AskMukthiGuru AI assistant "
                            "using Sarvam Bulbul TTS in accordance with EU AI Act Article 50."
                        ),
                        user_id_hash=user_id_hash,
                        metadata={
                            "language_code": lang,
                            "speaker": speaker,
                            "text_preview": req.text[:100],
                        },
                    )

                    is_wav = raw_audio_bytes.startswith(b"RIFF")
                    actual_format = "wav" if is_wav else "mp3"
                    tagged_audio_bytes = WatermarkingService.inject_audio_provenance(
                        audio_bytes=raw_audio_bytes,
                        manifest=manifest,
                        format=actual_format,
                    )
                    tagged_b64 = base64.b64encode(tagged_audio_bytes).decode("ascii")

                    # Try to record provenance in ontology graph asynchronously/non-blocking
                    try:
                        from services.provenance_ontology_service import (
                            get_provenance_ontology_service,
                        )

                        prov_service = get_provenance_ontology_service(
                            neo4j_driver=getattr(container, "neo4j_driver", None)
                        )
                        prov_service.record_provenance(manifest=manifest)
                    except Exception as p_err:
                        logger.debug("Failed to record audio provenance in ontology: %s", p_err)

                    return {
                        "audio": tagged_b64,
                        "audio_base64": tagged_b64,
                        "format": actual_format,
                        "mime_type": f"audio/{actual_format}",
                        "provenance": manifest.model_dump(),
                    }
                else:
                    raise Exception("Sarvam TTS returned empty audio list")
            else:
                logger.error(
                    f"Sarvam TTS failed with status {resp.status_code}: {sanitize_log_input(resp.text)}"
                )
                raise HTTPException(
                    status_code=502, detail="Speech synthesis failed. Please try again."
                )
    except Exception as e:
        logger.error(f"Error calling Sarvam TTS: {e}", exc_info=True)
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail="Speech synthesis failed. Please try again.")


class TranslateRequest(BaseModel):
    text: str = Field(..., max_length=10000)
    source_language_code: str = Field(default="en-IN")
    target_language_code: str = Field(..., min_length=2, max_length=10)


@router.post("/translate")
@limiter.limit(settings.chat_rate_limit)
async def translate_endpoint(
    request: Request,
    req: TranslateRequest,
    user: Optional[dict] = Depends(get_optional_user),
):
    api_key = settings.sarvam_api_key
    if not api_key or api_key.startswith("sk_dummy") or len(api_key) <= 10:
        raise HTTPException(
            status_code=500, detail="Translation service is not available at this time."
        )

    service = SarvamCloudService()
    translated = await service.translate_text(
        text=req.text,
        source_language_code=req.source_language_code,
        target_language_code=req.target_language_code,
    )
    return {
        "translated_text": translated,
        "source": req.source_language_code,
        "target": req.target_language_code,
    }
