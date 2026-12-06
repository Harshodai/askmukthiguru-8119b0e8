"""Isolated callable checks: stdlib only; full FastAPI/Celery integration still runs in CI."""

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock


def service_functions():
    """Execute actual utility/service functions without importing runtime credentials or clients."""
    path = Path(__file__).parents[1] / "services" / "whatsapp_service.py"
    tree = ast.parse(path.read_text())
    tree.body = [
        node
        for node in tree.body
        if not (isinstance(node, ast.ImportFrom) and node.module == "app.config")
    ]
    namespace = {"settings": SimpleNamespace(), "__name__": "isolated_whatsapp_service"}
    exec(compile(tree, str(path), "exec"), namespace)  # nosec B102 -- isolated AST load of repo file
    return namespace


class WhatsAppLinkSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.functions = service_functions()
        self.db = MagicMock()

    async def test_website_phone_field_cannot_create_confirmed_challenge(self):
        with self.assertRaises(ValueError):
            await self.functions["create_link_challenge"](self.db, "+919030690781")
        self.db.table.assert_not_called()

    async def test_challenge_cannot_exceed_fifteen_minutes(self):
        with self.assertRaises(ValueError):
            await self.functions["create_link_challenge"](
                self.db, "+919030690781", confirmed_whatsapp=True, expiry_minutes=16
            )
        self.db.table.assert_not_called()

    async def test_origin_challenge_keeps_no_plaintext_phone(self):
        _, row = await self.functions["create_link_challenge"](
            self.db, "+919030690781", confirmed_whatsapp=True
        )
        self.assertEqual(row["phone_number_raw"], "")
        self.assertEqual(len(row["phone_number_hash"]), 64)

    async def test_website_approval_stages_without_activating_account(self):
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(
            data=[{"phone_number_masked": "+91 *** 781"}]
        )
        result = await self.functions["verify_link_challenge"](
            self.db, "private-test-code", "user-a"
        )
        self.assertEqual(result["phone_number_masked"], "+91 *** 781")
        self.assertEqual(self.db.rpc.call_args.args[0], "stage_whatsapp_link")
        self.db.table.assert_not_called()

    async def test_foreign_phone_cannot_confirm_pending_account(self):
        async def missing_pending(*args):
            return None

        self.functions["pending_whatsapp_link"] = missing_pending
        result = await self.functions["confirm_whatsapp_link"](
            self.db, "+919000000000", "challenge-a"
        )
        self.assertFalse(result)
        self.db.rpc.assert_not_called()

    async def test_confirmed_origin_uses_atomic_redemption(self):
        async def pending(*args):
            return {"challenge_token_hash": "hashed-code", "confirmed_web_user_id": "user-a"}

        self.functions["pending_whatsapp_link"] = pending
        self.db.rpc.return_value.execute.return_value = SimpleNamespace(
            data=[{"user_id": "user-a"}]
        )
        self.assertTrue(
            await self.functions["confirm_whatsapp_link"](self.db, "+919030690781", "challenge-a")
        )
        self.db.rpc.assert_called_once_with(
            "redeem_whatsapp_link",
            {
                "p_token_hash": "hashed-code",
                "p_user_id": "user-a",
                "p_tenant_id": "oneness",
            },
        )

    async def test_stop_removes_both_optional_storage_permissions(self):
        await self.functions["optout_account_by_phone"](self.db, "+919030690781")
        update = self.db.table.return_value.update.call_args.args[0]
        self.assertEqual(update["status"], "opted_out")
        self.assertFalse(update["sync_history_consent"])
        self.assertFalse(update["memory_write_consent"])

    async def test_guided_menu_offers_questions_guides_and_linked_journey(self):
        menu = self.functions["build_whatsapp_guided_menu"]("+919030690781")
        buttons = menu["interactive"]["action"]["buttons"]
        self.assertEqual(
            [b["reply"]["id"] for b in buttons], ["btn_ask", "btn_guides", "btn_profile"]
        )

    async def test_practice_links_to_same_serene_mind_guide_as_website(self):
        reply = self.functions["whatsapp_website_reply"](
            "BTN_PRACTICE", "https://askmukthiguru.lovable.app"
        )
        self.assertIn("https://askmukthiguru.lovable.app/guides/serene-mind-practice", reply)
        self.assertIsNone(
            self.functions["whatsapp_website_reply"](
                "my spiritual question", "https://askmukthiguru.lovable.app"
            )
        )

    async def test_profile_navigation_contains_no_identity_or_link_token(self):
        reply = self.functions["whatsapp_website_reply"]("BTN_PROFILE", "https://evil.example")
        self.assertIn("https://askmukthiguru.lovable.app/profile?tab=journey", reply)
        self.assertNotIn("evil.example", reply)
        self.assertNotIn("token=", reply)


if __name__ == "__main__":
    unittest.main()
