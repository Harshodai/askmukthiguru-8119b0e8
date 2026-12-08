"""
WhatsApp Service — Identity Resolution, Cryptographic Two-Channel Linking, & DPDP Consent.
========================================================================================

Handles:
  1. Phone number sanitation, masking, and hashing.
  2. Single-use time-bounded link challenge tokens (stored hashed at rest).
  3. Two-channel account binding confirmation (web + WhatsApp).
  4. DPDP-compliant consent separation (channel history sync vs long-term memory).
  5. Cryptographic signature validation for Meta WhatsApp Cloud API webhooks.
  6. Crisis preemption detection and helpline response formatting.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from app.config import settings
from app.sanitization import sanitize_log_input

logger = logging.getLogger(__name__)

# Constants
DEFAULT_LINK_EXPIRY_MINUTES = 15
MAX_WHATSAPP_MSG_LENGTH = 4096

_PHONE_CLEAN_RE = re.compile(r"[^\d+]")
_MASK_PHONE_RE = re.compile(r"^(\+?\d{1,3})(\d{2})\d+(\d{3})$")

# Crisis regex matching acute self-harm / suicide
_CRISIS_PATTERNS = [
    re.compile(
        r"\b(suicid\w*|kill\s+myself|end(?:ing)?\s+my\s+life|want\s+to\s+die|harm\s+myself)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(no\s+reason\s+to\s+live|don'?t\s+want\s+to\s+live|better\s+off\s+dead)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(can'?t\s+go\s+on\s+living|ending\s+it\s+all)\b", re.IGNORECASE),
    re.compile(r"(आत्महत्या|मरना\s*चाहता|जीने\s*की\s*इच्छा\s*नहीं)", re.IGNORECASE),
]

CRISIS_HELPLINE_COPY = (
    "🙏 *You are precious, and you do not have to carry this alone.*\n\n"
    "If you or someone you know is in crisis or distress, free and confidential support is available 24/7:\n\n"
    "• *Tele-MANAS (India)*: Call *14416* or *1800-891-4416* (toll-free, 24/7, multi-lingual)\n"
    "• *National Emergency (India)*: Call *112*\n"
    "• *iCall*: *9152987821* (Mon–Sat, 8am–10pm)\n"
    "• *Vandrevala Foundation*: *+91 9999 666 555* (24/7)\n"
    "• *United States*: Call/Text *988* (Suicide & Crisis Lifeline)\n"
    "• *International*: Text *HOME* to *741741* (Crisis Text Line)\n\n"
    "Please reach out to a trusted professional, family member, or helpline right away."
)


def clean_phone(phone: str | None) -> str:
    """Normalize phone number: strip whitespace, whatsapp: prefix, keeping + and digits."""
    if not phone:
        return ""
    raw = str(phone).replace("whatsapp:", "").strip()
    digits = re.sub(r"[^\d]", "", raw)
    if not digits:
        return ""
    return f"+{digits}"


def mask_phone(phone: str | None) -> str:
    """Safely mask a phone number for UI display and safe logging (e.g. +91 98*** **210)."""
    cleaned = clean_phone(phone)
    if not cleaned:
        return ""
    if len(cleaned) < 8:
        return cleaned[:2] + "***" + cleaned[-2:]
    prefix = cleaned[:5]
    suffix = cleaned[-3:]
    return f"{prefix}*** **{suffix}"


def hash_phone(phone: str | None) -> str:
    """Deterministic SHA-256 hash of normalized phone number for DB lookup without plaintext."""
    cleaned = clean_phone(phone)
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


def generate_link_token() -> str:
    """Generate a high-entropy URL-safe cryptographic token for single-use account linking."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """SHA-256 hash of link token for secure storage at rest."""
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def validate_meta_signature(
    raw_body: bytes, header_signature: str | None, app_secret: str | None
) -> bool:
    """
    Validate X-Hub-Signature-256 against Meta App Secret using constant-time comparison.
    Fails closed if signature is missing, malformed, or secret is empty.
    """
    secret = (app_secret or getattr(settings, "meta_app_secret", "")).strip()
    if not secret:
        logger.error("META_APP_SECRET is not configured; rejecting request.")
        return False
    if not header_signature or not header_signature.startswith("sha256="):
        return False

    expected_sig = header_signature[7:].strip()
    computed_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed_sig, expected_sig)


def likely_crisis(text: str | None) -> bool:
    """Check if inbound text suggests acute crisis or self-harm."""
    if not text:
        return False
    clean = text.strip()
    return any(p.search(clean) for p in _CRISIS_PATTERNS)


def format_whatsapp_message(text: str, citations: list[str] | None = None) -> str:
    """Format markdown text and citations for WhatsApp delivery."""
    if not text:
        return ""
    # 1. Convert markdown bold **word** to *word*
    formatted = re.sub(r"\*\*([^*]+)\*\*", r"*\1*", text)
    # 2. Convert markdown links [Label](url) to Label (url)
    formatted = re.sub(r"\[([^\]]+)\]\((https?://[^\)]+)\)", r"\1 (\2)", formatted)
    # 3. Clean multiple spaces / newlines
    formatted = re.sub(r"\n{3,}", "\n\n", formatted).strip()

    # Append citations if present
    if citations:
        valid_cites: list[str] = []
        for c in citations:
            if isinstance(c, str) and c.strip():
                valid_cites.append(c.strip())
            elif isinstance(c, dict):
                url = c.get("url") or ""
                title = c.get("title") or c.get("video_id") or "Discourse Clip"
                if url:
                    valid_cites.append(f"{title}: {url}")
                elif title:
                    valid_cites.append(str(title))
            elif hasattr(c, "url"):
                url = getattr(c, "url", "")
                title = (
                    getattr(c, "title", None) or getattr(c, "video_id", None) or "Discourse Clip"
                )
                if url:
                    valid_cites.append(f"{title}: {url}")
                elif title:
                    valid_cites.append(str(title))
        if valid_cites:
            cites_str = "\n".join(f"• {c}" for c in valid_cites[:3])
            formatted += f"\n\n*Sources & Teachings:*\n{cites_str}"

    return formatted


# ---------------------------------------------------------------------------
# Database Operations (Async via Supabase Client)
# ---------------------------------------------------------------------------


async def create_link_challenge(
    supabase: Any,
    phone: str,
    confirmed_whatsapp: bool = False,
    expiry_minutes: int = DEFAULT_LINK_EXPIRY_MINUTES,
) -> tuple[str, dict[str, Any]]:
    """
    Generate a cryptographic single-use linking challenge and record it in Supabase.
    Returns (raw_token, challenge_row).
    """
    clean = clean_phone(phone)
    if not clean:
        raise ValueError("Phone number is required to create link challenge")

    if confirmed_whatsapp is not True:
        raise ValueError("Send LINK from your WhatsApp number to prove ownership")
    if not 1 <= expiry_minutes <= DEFAULT_LINK_EXPIRY_MINUTES:
        raise ValueError("Link expiry must be between 1 and 15 minutes")

    raw_token = generate_link_token()
    token_hash = hash_token(raw_token)
    p_hash = hash_phone(clean)
    p_masked = mask_phone(clean)

    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=expiry_minutes)

    challenge_row = {
        "challenge_token_hash": token_hash,
        "phone_number_hash": p_hash,
        "phone_number_masked": p_masked,
        "phone_number_raw": "",
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "confirmed_whatsapp": confirmed_whatsapp,
    }

    def _insert():
        return supabase.table("whatsapp_link_challenges").insert(challenge_row).execute()

    await asyncio.to_thread(_insert)
    logger.info(
        "Created WhatsApp link challenge for %s (expires: %s)",
        sanitize_log_input(p_masked),
        sanitize_log_input(expires_at.isoformat()),
    )
    return raw_token, challenge_row


async def verify_link_challenge(
    supabase: Any,
    token: str,
    user_id: str,
    tenant_id: str = "oneness",
) -> dict[str, Any]:
    """
    Stage authenticated website approval. A fresh signed WhatsApp reply must finish linking.
    """
    if not token or not token.strip():
        raise ValueError("Challenge token is required")
    if not user_id or not user_id.strip():
        raise ValueError("User ID is required")

    def _redeem():
        return supabase.rpc(
            "stage_whatsapp_link",
            {
                "p_token_hash": hash_token(token),
                "p_user_id": user_id,
            },
        ).execute()

    result = await asyncio.to_thread(_redeem)
    rows = getattr(result, "data", None)
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("Unable to confirm account linking")
    row = rows[0]
    bound_user = row.get("user_id") or row.get("confirmed_web_user_id")
    if bound_user is not None and str(bound_user) != user_id:
        raise ValueError("Unable to confirm account linking")
    return row


async def pending_whatsapp_link(
    supabase: Any, phone: str, challenge_id: str | None = None
) -> dict[str, Any] | None:
    """Pending website request visible only to its signed originating WhatsApp conversation."""

    def _query():
        query = (
            supabase.table("whatsapp_link_challenges")
            .select("id,challenge_token_hash,confirmed_web_user_id")
            .eq("phone_number_hash", hash_phone(phone))
            .eq("confirmed_whatsapp", True)
            .is_("consumed_at", "null")
            .gt("expires_at", datetime.now(UTC).isoformat())
            .not_.is_("confirmed_web_user_id", "null")
        )
        if challenge_id:
            query = query.eq("id", challenge_id)
        return query.order("created_at", desc=True).limit(1).execute()

    result = await asyncio.to_thread(_query)
    rows = getattr(result, "data", None) or []
    return rows[0] if rows else None


async def confirm_whatsapp_link(supabase: Any, phone: str, challenge_id: str) -> bool:
    """Only call from a raw-body-verified Meta event, never a website phone field."""
    pending = await pending_whatsapp_link(supabase, phone, challenge_id)
    if not pending:
        return False

    def _redeem():
        return supabase.rpc(
            "redeem_whatsapp_link",
            {
                "p_token_hash": pending["challenge_token_hash"],
                "p_user_id": pending["confirmed_web_user_id"],
                "p_tenant_id": "oneness",
            },
        ).execute()

    result = await asyncio.to_thread(_redeem)
    return bool(getattr(result, "data", None))


async def get_link_status(supabase: Any, user_id: str) -> dict[str, Any]:
    """Retrieve WhatsApp link status and DPDP consent settings for a user."""

    def _query():
        return (
            supabase.table("whatsapp_account_links")
            .select("*")
            .eq("user_id", user_id)
            .eq("status", "active")
            .order("linked_at", desc=True)
            .limit(1)
            .execute()
        )

    res = await asyncio.to_thread(_query)
    rows = getattr(res, "data", []) or []
    if not rows:
        return {
            "linked": False,
            "masked_phone": None,
            "sync_history_consent": False,
            "memory_write_consent": False,
            "linked_at": None,
        }

    link = rows[0]
    return {
        "linked": True,
        "masked_phone": link.get("phone_number_masked"),
        "sync_history_consent": bool(link.get("sync_history_consent", False)),
        "memory_write_consent": bool(link.get("memory_write_consent", False)),
        "linked_at": link.get("linked_at"),
    }


async def has_whatsapp_memory_consent(supabase: Any, session_id: str, user_id: str) -> bool:
    """Recheck channel consent before shared memory writes; a database failure means no consent."""
    from httpx import HTTPError
    from postgrest.exceptions import APIError

    if supabase is None or not session_id.startswith("wa_"):
        return False
    try:

        def _query():
            return (
                supabase.table("whatsapp_account_links")
                .select("id")
                .eq("id", session_id[3:])
                .eq("user_id", user_id)
                .eq("status", "active")
                .eq("memory_write_consent", True)
                .limit(1)
                .execute()
            )

        result = await asyncio.to_thread(_query)
        return bool(getattr(result, "data", None))
    except (HTTPError, APIError, ValueError, OSError):
        return False


async def update_link_consent(
    supabase: Any,
    user_id: str,
    sync_history_consent: bool | None = None,
    memory_write_consent: bool | None = None,
) -> dict[str, Any]:
    """Decoupled DPDP update for channel history sync and long-term memory permissions."""
    updates: dict[str, Any] = {"updated_at": datetime.now(UTC).isoformat()}
    if sync_history_consent is not None:
        updates["sync_history_consent"] = bool(sync_history_consent)
    if memory_write_consent is not None:
        updates["memory_write_consent"] = bool(memory_write_consent)

    def _update():
        return (
            supabase.table("whatsapp_account_links")
            .update(updates)
            .eq("user_id", user_id)
            .eq("status", "active")
            .execute()
        )

    res = await asyncio.to_thread(_update)
    rows = getattr(res, "data", []) or []
    if not rows:
        raise ValueError("No active WhatsApp account link found for this user")

    link = rows[0]
    return {
        "linked": True,
        "masked_phone": link.get("phone_number_masked"),
        "sync_history_consent": bool(link.get("sync_history_consent", False)),
        "memory_write_consent": bool(link.get("memory_write_consent", False)),
        "linked_at": link.get("linked_at"),
    }


async def unlink_account(supabase: Any, user_id: str) -> bool:
    """Disconnect WhatsApp number and revoke active binding."""
    now = datetime.now(UTC).isoformat()

    def _revoke():
        return (
            supabase.table("whatsapp_account_links")
            .update(
                {
                    "status": "unlinked",
                    "revoked_at": now,
                    "sync_history_consent": False,
                    "memory_write_consent": False,
                    "updated_at": now,
                }
            )
            .eq("user_id", user_id)
            .eq("status", "active")
            .execute()
        )

    res = await asyncio.to_thread(_revoke)
    rows = getattr(res, "data", []) or []
    logger.info(
        "Unlinked WhatsApp account for user %s (rows affected: %d)",
        sanitize_log_input(user_id),
        len(rows),
    )
    return len(rows) > 0


async def get_account_link_by_phone(supabase: Any, phone: str) -> dict[str, Any] | None:
    """Lookup active account link binding for a WhatsApp phone number."""
    p_hash = hash_phone(phone)
    if not p_hash:
        return None

    def _query():
        return (
            supabase.table("whatsapp_account_links")
            .select("*")
            .eq("phone_number_hash", p_hash)
            .eq("status", "active")
            .limit(1)
            .execute()
        )

    res = await asyncio.to_thread(_query)
    rows = getattr(res, "data", []) or []
    return rows[0] if rows else None


async def optout_account_by_phone(supabase: Any, phone: str) -> bool:
    """Mark WhatsApp account link as opted_out when user sends STOP."""
    p_hash = hash_phone(phone)
    if not p_hash or not supabase:
        return False
    now = datetime.now(UTC).isoformat()

    def _optout():
        return (
            supabase.table("whatsapp_account_links")
            .update(
                {
                    "status": "opted_out",
                    "sync_history_consent": False,
                    "memory_write_consent": False,
                    "updated_at": now,
                }
            )
            .eq("phone_number_hash", p_hash)
            .eq("status", "active")
            .execute()
        )

    res = await asyncio.to_thread(_optout)
    rows = getattr(res, "data", []) or []
    logger.info(
        "Opted out WhatsApp account for phone hash %s (rows affected: %d)",
        sanitize_log_input(p_hash[:8]),
        len(rows),
    )
    return len(rows) > 0


async def resume_account_by_phone(supabase: Any, phone: str) -> bool:
    """Restore WhatsApp account link from opted_out back to active when user sends START."""
    p_hash = hash_phone(phone)
    if not p_hash or not supabase:
        return False
    now = datetime.now(UTC).isoformat()

    def _resume():
        return (
            supabase.table("whatsapp_account_links")
            .update({"status": "active", "updated_at": now})
            .eq("phone_number_hash", p_hash)
            .eq("status", "opted_out")
            .execute()
        )

    res = await asyncio.to_thread(_resume)
    rows = getattr(res, "data", []) or []
    logger.info(
        "Resumed WhatsApp account for phone hash %s (rows affected: %d)",
        sanitize_log_input(p_hash[:8]),
        len(rows),
    )
    return len(rows) > 0


def get_whatsapp_redis():
    """Get Redis client for WhatsApp session and pause state management."""
    redis_url = getattr(settings, "redis_url", None)
    if not redis_url:
        return None
    try:
        import redis

        return redis.Redis.from_url(redis_url, decode_responses=True)
    except Exception as exc:
        logger.warning("Failed to initialize Redis for WhatsApp: %s", sanitize_log_input(exc))
        return None


def pause_whatsapp_ai(phone_hash: str, duration_seconds: int = 3600) -> bool:
    """Pause automated AI replies for phone_hash to allow manual human coexistence on phone app."""
    r = get_whatsapp_redis()
    if not r:
        return False
    try:
        r.set(f"wa:pause:{phone_hash}", "1", ex=duration_seconds)
        logger.info(
            "WhatsApp AI paused for %s for %d seconds",
            sanitize_log_input(phone_hash[:8]),
            duration_seconds,
        )
        return True
    except Exception as exc:
        logger.warning("Failed setting WhatsApp AI pause: %s", sanitize_log_input(exc))
        return False


def is_whatsapp_ai_paused(phone_hash: str) -> bool:
    """Check if automated AI replies are currently paused for human handoff."""
    r = get_whatsapp_redis()
    if not r:
        return False
    try:
        return bool(r.exists(f"wa:pause:{phone_hash}"))
    except Exception as exc:
        logger.warning("Failed checking WhatsApp AI pause: %s", sanitize_log_input(exc))
        return False


def resume_whatsapp_ai(phone_hash: str) -> bool:
    """Resume automated AI replies immediately."""
    r = get_whatsapp_redis()
    if not r:
        return False
    try:
        r.delete(f"wa:pause:{phone_hash}")
        logger.info("WhatsApp AI resumed for %s", sanitize_log_input(phone_hash[:8]))
        return True
    except Exception as exc:
        logger.warning("Failed deleting WhatsApp AI pause: %s", sanitize_log_input(exc))
        return False


def clear_whatsapp_session(phone_hash: str) -> bool:
    """Clear conversation session cache in Redis when user sends RESET/CLEAR."""
    r = get_whatsapp_redis()
    if not r:
        return False
    try:
        r.delete(f"wa:session:{phone_hash}", f"whatsapp:session:{phone_hash}")
        logger.info("Cleared WhatsApp session for %s", sanitize_log_input(phone_hash[:8]))
        return True
    except Exception as exc:
        logger.warning("Failed clearing WhatsApp session: %s", sanitize_log_input(exc))
        return False


def build_meta_interactive_buttons(
    to_number: str,
    body_text: str,
    buttons: list[tuple[str, str]],
    header_text: str | None = None,
    footer_text: str = "AskMukthiGuru",
) -> dict[str, Any]:
    """
    Build Meta WhatsApp Cloud API interactive quick-reply button payload.
    Supports up to 3 buttons (Meta limit).
    buttons: list of (button_id, button_title) where title <= 20 chars, id <= 256 chars.
    """
    target_phone = clean_phone(to_number)
    button_objs = [
        {
            "type": "reply",
            "reply": {
                "id": str(b_id)[:256],
                "title": str(b_title)[:20],
            },
        }
        for b_id, b_title in buttons[:3]
    ]
    payload: dict[str, Any] = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": target_phone,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text[:1024]},
            "action": {"buttons": button_objs},
        },
    }
    if header_text:
        payload["interactive"]["header"] = {"type": "text", "text": header_text[:60]}
    if footer_text:
        payload["interactive"]["footer"] = {"text": footer_text[:60]}
    return payload


def build_whatsapp_guided_menu(to_number: str, guides: bool = False) -> dict[str, Any]:
    """Reuse native three-button menus; account resolution happens before dispatch."""
    return build_meta_interactive_buttons(
        to_number=to_number,
        header_text="AskMukthiGuru · Guides" if guides else "AskMukthiGuru",
        body_text=(
            "Choose a website guide to read at your own pace."
            if guides
            else "Your account is connected. Ask a spiritual question, explore a guide, or continue your journey. History and memory follow your Profile choices."
        ),
        buttons=(
            [
                ("guide_spiritual", "Spiritual Guidance"),
                ("guide_serene", "3-minute Practice"),
                ("guide_spirit", "Spirit Guides"),
            ]
            if guides
            else [
                ("btn_ask", "Ask a Question"),
                ("btn_guides", "Explore Guides"),
                ("btn_profile", "My Journey"),
            ]
        ),
    )


def whatsapp_website_reply(command: str, base_url: str) -> str | None:
    """Fixed website destinations only; never include account/session credentials."""
    destinations = {
        "GUIDE_SPIRITUAL": ("Spiritual guidance, with sources", "/guides/ai-spiritual-companion"),
        "GUIDE_SERENE": ("3-minute Serene Mind practice", "/guides/serene-mind-practice"),
        "BTN_PRACTICE": ("3-minute Serene Mind practice", "/guides/serene-mind-practice"),
        "TODAY'S PRACTICE": ("3-minute Serene Mind practice", "/guides/serene-mind-practice"),
        "GUIDE_SPIRIT": ("Spirit guides: reflection and discernment", "/guides/spirit-guides"),
        "BTN_PROFILE": ("Continue your journey and saved reflections", "/profile?tab=journey"),
        "PROFILE": ("Continue your journey and saved reflections", "/profile?tab=journey"),
        "PRIVACY": ("Manage history and memory consent", "/profile?tab=memory"),
    }
    destination = destinations.get(command.upper().strip())
    if destination is None:
        return None
    # Only approved public hosts; configuration cannot inject a credential-bearing link.
    origin = base_url.rstrip("/")
    if origin not in {"https://askmukthiguru.com", "https://askmukthiguru.lovable.app"}:
        origin = "https://askmukthiguru.lovable.app"
    title, path = destination
    return f"*{title}*\n\n{origin}{path}\n\nSign in with your linked website account for private pages. Send MENU to return, PRIVACY to manage consent, or STOP to pause messages."
