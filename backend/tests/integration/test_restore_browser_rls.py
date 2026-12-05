"""Exercise restore policy using the same authenticated PostgREST role as the browser."""

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest
from postgrest import SyncPostgrestClient

from services.personalization import restore_fence

pytestmark = pytest.mark.skipif(
    os.getenv("RESTORE_BROWSER_RLS_DISPOSABLE") != "1", reason="Disposable stack only"
)

URL = "http://editorial-integration-rest:3000"
SECRET = "disposable-conversation-history-fixture-secret"
OWNER = "81818181-2222-4222-8222-222222222222"
FOREIGN = "81818181-4444-8444-8444-444444444444"


def browser_client(user_id: str) -> SyncPostgrestClient:
    token = jwt.encode(
        {
            "role": "authenticated",
            "sub": user_id,
            "exp": datetime.now(UTC) + timedelta(minutes=5),
        },
        SECRET,
        algorithm="HS256",
    )
    return SyncPostgrestClient(URL, headers={"Authorization": f"Bearer {token}"})


def test_browser_personal_rows_are_hidden_until_restore_replay_clears():
    conversation_id, message_id, citation_id, user_profile_id = (str(uuid4()) for _ in range(4))
    activity_rows = {
        table: str(uuid4()) for table in ("notes", "meditation_sessions", "user_course_progress")
    }
    tables = {
        **activity_rows,
        "profiles": OWNER,
        "user_profiles": user_profile_id,
        "conversations": conversation_id,
        "chat_messages": message_id,
        "message_citations": citation_id,
    }

    def read(client, table, row_id):
        return client.table(table).select("id").eq("id", row_id).execute().data

    with (
        SyncPostgrestClient(URL) as service,
        browser_client(OWNER) as owner,
        browser_client(FOREIGN) as foreign,
    ):
        for table, row_id in activity_rows.items():
            service.table(table).insert({"id": row_id, "user_id": OWNER}).execute()
        service.table("profiles").insert({"id": OWNER}).execute()
        service.table("user_profiles").insert({"id": user_profile_id, "user_id": OWNER}).execute()
        service.table("conversations").insert(
            {"id": conversation_id, "user_id": OWNER, "title": "Synthetic private history"}
        ).execute()
        service.table("chat_messages").insert(
            {
                "id": message_id,
                "conversation_id": conversation_id,
                "role": "user",
                "content": "Synthetic private message",
            }
        ).execute()
        service.table("message_citations").insert(
            {
                "id": citation_id,
                "message_id": message_id,
                "video_id": "fixture",
                "guru_id": "fixture",
                "verbatim_text": "Synthetic citation.",
                "source_text_hash": "fixture",
            }
        ).execute()
        for table, row_id in tables.items():
            assert read(owner, table, row_id) == [{"id": row_id}]
            assert read(foreign, table, row_id) == []

        watermark = datetime.now(UTC)
        restore_fence.set_fence(service, snapshot_watermark=watermark, reason="disposable fixture")
        for table, row_id in tables.items():
            assert read(owner, table, row_id) == []
            assert read(service, table, row_id) == [{"id": row_id}]

        restore_fence.clear_fence(service, ledger_high_water=watermark)
        for table, row_id in tables.items():
            assert read(owner, table, row_id) == [{"id": row_id}]
            assert read(foreign, table, row_id) == []
