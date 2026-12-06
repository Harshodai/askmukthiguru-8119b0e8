"""
Tests for WhatsApp Meta Cloud API Webhook, Account Linking, and DPDP Consent.
=============================================================================
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from services.whatsapp_service import (
    clean_phone,
    confirm_whatsapp_link,
    create_link_challenge,
    format_whatsapp_message,
    generate_link_token,
    hash_phone,
    hash_token,
    likely_crisis,
    mask_phone,
    unlink_account,
    update_link_consent,
    validate_meta_signature,
    verify_link_challenge,
)
from tasks.whatsapp_tasks import process_whatsapp_turn_task


@pytest.fixture
def client():
    from app.main import app as current_app

    return TestClient(current_app)


# ---------------------------------------------------------------------------
# Unit Tests: Phone Utilities & Cryptography
# ---------------------------------------------------------------------------


def test_clean_and_mask_phone():
    assert clean_phone("whatsapp:+919876543210") == "+919876543210"
    assert clean_phone("  +91 98765 43210  ") == "+919876543210"
    assert clean_phone(None) == ""

    assert mask_phone("+919876543210") == "+9198*** **210"
    assert mask_phone("+14155238886") == "+1415*** **886"
    assert mask_phone("123") == "+1***23"
    assert mask_phone("") == ""


def test_hash_phone_deterministic():
    h1 = hash_phone("+919876543210")
    h2 = hash_phone("whatsapp:+91 98765 43210")
    assert h1 == h2
    assert len(h1) == 64
    assert hash_phone(None) == ""


def test_challenge_tokens_are_unique_and_hashed():
    t1 = generate_link_token()
    t2 = generate_link_token()
    assert t1 != t2
    assert len(t1) >= 32

    h1 = hash_token(t1)
    h2 = hash_token(t1)
    assert h1 == h2
    assert len(h1) == 64


def test_meta_signature_validation():
    secret = "test_meta_secret_key"
    body = b'{"object":"whatsapp_business_account"}'
    computed = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    valid_header = f"sha256={computed}"

    assert validate_meta_signature(body, valid_header, secret) is True
    assert validate_meta_signature(body, "sha256=invalid_hex", secret) is False
    assert validate_meta_signature(body, None, secret) is False
    assert validate_meta_signature(body, valid_header, "") is False


def test_crisis_preemption_detection():
    assert likely_crisis("I want to kill myself") is True
    assert likely_crisis("I want to end my life right now") is True
    assert likely_crisis("I feel like ending my life, please help") is True
    assert likely_crisis("Feeling suicidal and hopeless") is True
    assert likely_crisis("मरना चाहता हूँ") is True
    assert likely_crisis("What is the nature of suffering according to Krishnaji?") is False
    assert likely_crisis("How do I meditate?") is False
    assert likely_crisis("") is False


def test_whatsapp_formatting():
    markdown = "Here is **bold teaching** and a link to [AskMukthiGuru](https://askmukthiguru.com)."
    formatted = format_whatsapp_message(markdown, ["Sri Preethaji - The Art of Inner Peace"])
    assert "*bold teaching*" in formatted
    assert "AskMukthiGuru (https://askmukthiguru.com)" in formatted
    assert "Sri Preethaji - The Art of Inner Peace" in formatted


# ---------------------------------------------------------------------------
# Integration Tests: Meta Webhook GET Verification
# ---------------------------------------------------------------------------


def test_meta_webhook_verification_success(client, monkeypatch):
    monkeypatch.setattr(settings, "meta_verify_token", "my_secret_verify_token")

    response = client.get(
        "/api/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "my_secret_verify_token",
            "hub.challenge": "1158201211",
        },
    )
    assert response.status_code == 200
    assert response.text == "1158201211"


def test_meta_webhook_verification_token_mismatch(client, monkeypatch):
    monkeypatch.setattr(settings, "meta_verify_token", "correct_token")

    response = client.get(
        "/api/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong_token",
            "hub.challenge": "1158201211",
        },
    )
    assert response.status_code == 403


def test_meta_webhook_verification_invalid_mode(client, monkeypatch):
    monkeypatch.setattr(settings, "meta_verify_token", "my_token")

    response = client.get(
        "/api/whatsapp/webhook",
        params={
            "hub.mode": "unsubscribe",
            "hub.verify_token": "my_token",
            "hub.challenge": "1158201211",
        },
    )
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Integration Tests: Meta Webhook POST Inbound Handling
# ---------------------------------------------------------------------------


def test_meta_webhook_post_signature_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "meta_app_secret", "super_secret_app_key")

    response = client.post(
        "/api/whatsapp/webhook",
        json={"entry": []},
        headers={"X-Hub-Signature-256": "sha256=invalid"},
    )
    assert response.status_code == 403


def test_meta_webhook_post_crisis_preemption(client, monkeypatch):
    monkeypatch.setattr(settings, "meta_app_secret", "")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.crisis_1",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "I want to end my life"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    with patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send:
        resp = client.post("/api/whatsapp/webhook", json=payload)
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}
        assert mock_send.called
        args, _ = mock_send.call_args
        assert args[0] == "100200300"
        assert args[1] == "+919876543210"
        assert "Tele-MANAS" in args[2]
        assert "14416" in args[2]


def test_meta_webhook_post_link_command(client, monkeypatch):
    from app.dependencies import get_container_async
    from app.main import app

    monkeypatch.setattr(settings, "meta_app_secret", "")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.link_1",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "LINK"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    mock_db = MagicMock()
    mock_db.table.return_value.insert.return_value.execute.return_value = MagicMock(data=[{}])
    mock_container = MagicMock()
    mock_container.supabase_client = mock_db

    app.dependency_overrides[get_container_async] = lambda: mock_container
    try:
        with patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send:
            resp = client.post("/api/whatsapp/webhook", json=payload)
            assert resp.status_code == 200
            assert mock_send.called
            args, _ = mock_send.call_args
            assert "Connect AskMukthiGuru Account" in args[2]
            assert "/link-whatsapp#code=" in args[2]
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_meta_webhook_post_privacy_commands(client, monkeypatch):
    from app.dependencies import get_container_async
    from app.main import app

    monkeypatch.setattr(settings, "meta_app_secret", "")

    mock_db = MagicMock()
    mock_db.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{"status": "opted_out"}]
    )
    mock_container = MagicMock()
    mock_container.supabase_client = mock_db

    # STOP command
    payload_stop = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.stop_1",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "STOP"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }
    app.dependency_overrides[get_container_async] = lambda: mock_container
    try:
        with patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send:
            resp = client.post("/api/whatsapp/webhook", json=payload_stop)
            assert resp.status_code == 200
            assert "opted out" in mock_send.call_args[0][2]

        # RESET command
        payload_reset = {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "metadata": {"phone_number_id": "100200300"},
                                "messages": [
                                    {
                                        "id": "wamid.reset_1",
                                        "from": "919876543210",
                                        "type": "text",
                                        "text": {"body": "RESET"},
                                    }
                                ],
                            }
                        }
                    ]
                }
            ]
        }
        with (
            patch("app.api.whatsapp.clear_whatsapp_session", return_value=True),
            patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send,
        ):
            resp = client.post("/api/whatsapp/webhook", json=payload_reset)
            assert resp.status_code == 200
            assert "Temporary session cleared" in mock_send.call_args[0][2]
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_meta_webhook_deduplication(client, monkeypatch):
    monkeypatch.setattr(settings, "meta_app_secret", "")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.dedup_test_100",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "HELP"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }
    with patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send:
        # First delivery
        client.post("/api/whatsapp/webhook", json=payload)
        assert mock_send.call_count == 1

        # Second delivery of same wamid
        client.post("/api/whatsapp/webhook", json=payload)
        assert mock_send.call_count == 1  # Not sent again


# ---------------------------------------------------------------------------
# Account Linking & DPDP Consent Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_linking_lifecycle():
    fake_db = MagicMock()
    phone = "+919876543210"
    user_id = "user_12345_uuid"

    # 1. Create challenge
    fake_db.table.return_value.insert.return_value.execute.return_value = MagicMock(data=[{}])
    token, challenge = await create_link_challenge(fake_db, phone, confirmed_whatsapp=True)
    assert token
    assert challenge["phone_number_masked"] == "+9198*** **210"

    # 2. Stage challenge from website approval (`stage_whatsapp_link` RPC), then confirm from
    #    signed WhatsApp reply (`redeem_whatsapp_link` RPC).
    linked_row = {
        "user_id": user_id,
        "phone_number_masked": "+9198*** **210",
        "status": "active",
        "sync_history_consent": False,
        "memory_write_consent": False,
        "linked_at": datetime.now(UTC).isoformat(),
    }
    fake_db.rpc.return_value.execute.return_value = MagicMock(data=[linked_row])

    linked = await verify_link_challenge(fake_db, token, user_id)
    assert linked["user_id"] == user_id
    assert linked["sync_history_consent"] is False
    assert linked["memory_write_consent"] is False
    fake_db.rpc.assert_called_once_with(
        "stage_whatsapp_link",
        {"p_token_hash": hash_token(token), "p_user_id": user_id},
    )

    fake_db.rpc.reset_mock()
    pending_row = {
        "id": "challenge-1",
        "challenge_token_hash": hash_token(token),
        "confirmed_web_user_id": user_id,
    }
    fake_db.table.return_value.select.return_value.eq.return_value.eq.return_value.is_.return_value.gt.return_value.not_.is_.return_value.eq.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[pending_row]
    )
    assert await confirm_whatsapp_link(fake_db, phone, "challenge-1") is True
    fake_db.rpc.assert_called_once_with(
        "redeem_whatsapp_link",
        {"p_token_hash": hash_token(token), "p_user_id": user_id, "p_tenant_id": "oneness"},
    )

    # 3. Replayed, expired or unknown token: the RPC returns no row. One message for all three,
    #    so the response does not tell an attacker which case it hit.
    fake_db.rpc.return_value.execute.return_value = MagicMock(data=[])
    with pytest.raises(ValueError, match="Unable to confirm account linking"):
        await verify_link_challenge(fake_db, token, user_id)

    # 4. A row bound to a different user must never be accepted.
    fake_db.rpc.return_value.execute.return_value = MagicMock(
        data=[{**linked_row, "user_id": "someone_else"}]
    )
    with pytest.raises(ValueError, match="Unable to confirm account linking"):
        await verify_link_challenge(fake_db, token, user_id)

    # 5. Consent decoupling update
    fake_db.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[
            {
                "phone_number_masked": "+9198*** **210",
                "sync_history_consent": True,
                "memory_write_consent": False,
                "linked_at": datetime.now(UTC).isoformat(),
            }
        ]
    )
    consent = await update_link_consent(fake_db, user_id, sync_history_consent=True)
    assert consent["sync_history_consent"] is True
    assert consent["memory_write_consent"] is False

    # 6. Unlink
    fake_db.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{"status": "unlinked"}]
    )
    assert await unlink_account(fake_db, user_id) is True


# ---------------------------------------------------------------------------
# Celery Durable Task Tests
# ---------------------------------------------------------------------------


def test_celery_task_crisis_preemption():
    with patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send:
        result = process_whatsapp_turn_task(
            channel="meta",
            phone="+919876543210",
            user_message="I cannot take this anymore, I want to kill myself",
            metadata={"phone_number_id": "100200300"},
        )
        assert result["status"] == "crisis_preempted"
        assert mock_send.called
        assert "Tele-MANAS" in mock_send.call_args[0][2]


def test_meta_webhook_unlinked_user_gated(client, monkeypatch):
    from app.dependencies import get_container_async
    from app.main import app

    monkeypatch.setattr(settings, "meta_app_secret", "")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.unlinked_query_1",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "How can I attain inner peace?"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    mock_db = MagicMock()
    # No active link row
    mock_db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[]
    )
    # Challenge insert succeeds
    mock_db.table.return_value.insert.return_value.execute.return_value = MagicMock(data=[{}])

    mock_container = MagicMock()
    mock_container.supabase_client = mock_db

    app.dependency_overrides[get_container_async] = lambda: mock_container
    try:
        with patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send:
            resp = client.post("/api/whatsapp/webhook", json=payload)
            assert resp.status_code == 200
            assert mock_send.called
            sent_body = mock_send.call_args[0][2]
            assert "Welcome to AskMukthiGuru on WhatsApp" in sent_body
            assert "/link-whatsapp#code=" in sent_body
            assert "authenticate and connect" in sent_body
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_meta_webhook_linked_user_start_greeting(client, monkeypatch):
    from app.dependencies import get_container_async
    from app.main import app

    monkeypatch.setattr(settings, "meta_app_secret", "")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.linked_start_1",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "START"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    challenges_table = MagicMock()
    challenges_table.select.return_value.eq.return_value.eq.return_value.is_.return_value.gt.return_value.not_.is_.return_value.order.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[]
    )
    links_table = MagicMock()
    links_table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[{"user_id": "usr-123", "status": "active"}]
    )
    links_table.update.return_value.eq.return_value.eq.return_value.execute.return_value = (
        MagicMock(data=[{}])
    )
    mock_db = MagicMock()
    mock_db.table.side_effect = lambda name: (
        challenges_table if name == "whatsapp_link_challenges" else links_table
    )
    mock_container = MagicMock()
    mock_container.supabase_client = mock_db

    app.dependency_overrides[get_container_async] = lambda: mock_container
    try:
        with patch("tasks.whatsapp_tasks._send_meta_interactive") as mock_send_interactive:
            resp = client.post("/api/whatsapp/webhook", json=payload)
            assert resp.status_code == 200
            assert mock_send_interactive.called
            call_args = mock_send_interactive.call_args[0]
            interactive_payload = call_args[1]
            header_text = interactive_payload["interactive"]["header"]["text"]
            body_text = interactive_payload["interactive"]["body"]["text"]
            assert header_text == "AskMukthiGuru"
            assert "Your account is connected" in body_text
            buttons = interactive_payload["interactive"]["action"]["buttons"]
            assert [button["reply"]["id"] for button in buttons] == [
                "btn_ask",
                "btn_guides",
                "btn_profile",
            ]
    finally:
        app.dependency_overrides.pop(get_container_async, None)


# ---------------------------------------------------------------------------
# Unit & Integration Tests: Message Splitting, Interactive Buttons, Coexistence & Pause
# ---------------------------------------------------------------------------


def test_split_whatsapp_message():
    from tasks.whatsapp_tasks import _split_whatsapp_message

    # 1. Short text -> 1 chunk
    short = "This is a brief spiritual response."
    assert _split_whatsapp_message(short, max_chars=100) == [short]

    # 2. Paragraph split
    p1 = "First teaching paragraph." * 5  # ~125 chars
    p2 = "Second teaching paragraph." * 5  # ~130 chars
    text = f"{p1}\n\n{p2}"
    chunks = _split_whatsapp_message(text, max_chars=150)
    assert len(chunks) == 2
    assert chunks[0] == p1
    assert chunks[1] == p2

    # 3. Empty text
    assert _split_whatsapp_message("") == []


def test_build_meta_interactive_buttons():
    from services.whatsapp_service import build_meta_interactive_buttons

    payload = build_meta_interactive_buttons(
        to_number="+919876543210",
        header_text="Header Title",
        body_text="Please select an option:",
        buttons=[
            ("btn_1", "Option 1"),
            ("btn_2", "Option 2 with very long title that exceeds twenty chars"),
            ("btn_3", "Option 3"),
            ("btn_4", "Ignored 4th Option"),
        ],
    )
    assert payload["messaging_product"] == "whatsapp"
    assert payload["type"] == "interactive"
    action_btns = payload["interactive"]["action"]["buttons"]
    assert len(action_btns) == 3  # Capped at 3
    assert action_btns[0]["reply"]["id"] == "btn_1"
    assert action_btns[0]["reply"]["title"] == "Option 1"
    # Title truncated to 20 chars
    assert len(action_btns[1]["reply"]["title"]) <= 20
    assert payload["interactive"]["header"]["text"] == "Header Title"


def test_whatsapp_ai_pause_and_resume():
    from services.whatsapp_service import (
        is_whatsapp_ai_paused,
        pause_whatsapp_ai,
        resume_whatsapp_ai,
    )

    fake_store = {}

    class MockRedis:
        def set(self, key, val, ex=None):
            fake_store[key] = val

        def exists(self, key):
            return 1 if key in fake_store else 0

        def delete(self, *keys):
            for k in keys:
                fake_store.pop(k, None)

    with patch("services.whatsapp_service.get_whatsapp_redis", return_value=MockRedis()):
        p_hash = "fake_phone_hash_12345"
        assert is_whatsapp_ai_paused(p_hash) is False
        pause_whatsapp_ai(p_hash, duration_seconds=3600)
        assert is_whatsapp_ai_paused(p_hash) is True
        resume_whatsapp_ai(p_hash)
        assert is_whatsapp_ai_paused(p_hash) is False


@pytest.mark.asyncio
async def test_optout_and_resume_account_by_phone():
    from services.whatsapp_service import optout_account_by_phone, resume_account_by_phone

    mock_db = MagicMock()
    mock_db.table.return_value.update.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{"status": "opted_out"}]
    )
    mock_db.table.return_value.update.return_value.eq.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{"status": "active"}]
    )

    res_opt = await optout_account_by_phone(mock_db, "+919876543210")
    assert res_opt is True

    res_res = await resume_account_by_phone(mock_db, "+919876543210")
    assert res_res is True


def test_meta_webhook_human_coexistence_pause(client, monkeypatch):
    from app.dependencies import get_container_async
    from app.main import app

    monkeypatch.setattr(settings, "meta_app_secret", "")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.human_req_1",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "HUMAN"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    mock_container = MagicMock()
    app.dependency_overrides[get_container_async] = lambda: mock_container
    try:
        with (
            patch("app.api.whatsapp.pause_whatsapp_ai", return_value=True) as mock_pause,
            patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send,
        ):
            resp = client.post("/api/whatsapp/webhook", json=payload)
            assert resp.status_code == 200
            assert mock_pause.called
            assert mock_send.called
            sent_body = mock_send.call_args[0][2]
            assert "Automated replies paused for 60 minutes." in sent_body
            assert "Send RESUME to resume automation." in sent_body
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_meta_webhook_interactive_reply_received(client, monkeypatch):
    from app.dependencies import get_container_async
    from app.main import app

    monkeypatch.setattr(settings, "meta_app_secret", "")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},
                            "messages": [
                                {
                                    "id": "wamid.btn_reply_1",
                                    "from": "919876543210",
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "button_reply",
                                        "button_reply": {
                                            "id": "btn_human",
                                            "title": "Human Help",
                                        },
                                    },
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    mock_container = MagicMock()
    app.dependency_overrides[get_container_async] = lambda: mock_container
    try:
        with (
            patch("app.api.whatsapp.pause_whatsapp_ai", return_value=True) as mock_pause,
            patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send,
        ):
            resp = client.post("/api/whatsapp/webhook", json=payload)
            assert resp.status_code == 200
            assert mock_pause.called
            assert mock_send.called
            sent_body = mock_send.call_args[0][2]
            assert "Automated replies paused for 60 minutes." in sent_body
    finally:
        app.dependency_overrides.pop(get_container_async, None)


def test_meta_webhook_mismatched_phone_id_rejected(client, monkeypatch):
    monkeypatch.setattr(settings, "meta_app_secret", "")
    monkeypatch.setattr(settings, "meta_phone_number_id", "999888777")

    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "metadata": {"phone_number_id": "100200300"},  # Mismatched ID
                            "messages": [
                                {
                                    "id": "wamid.spoof_1",
                                    "from": "919876543210",
                                    "type": "text",
                                    "text": {"body": "HELP"},
                                }
                            ],
                        }
                    }
                ]
            }
        ]
    }

    with patch("tasks.whatsapp_tasks._send_meta_outbound") as mock_send:
        resp = client.post("/api/whatsapp/webhook", json=payload)
        assert resp.status_code == 200
        # Mismatched phone_number_id was ignored
        assert not mock_send.called
