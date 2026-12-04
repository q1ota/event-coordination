from unittest import TestCase
from unittest.mock import Mock

from event_coordination.bot.telegram import TelegramClient, TelegramError
from event_coordination.chats.telegram import GroupBot
from event_coordination.chats.token import telegram_token
from event_coordination.errors import ValidationError


class RecordingClient:
    def __init__(self, results=None):
        self.calls = []
        self.results = {} if results is None else results

    def call(self, method, params=None, *, timeout=15):
        self.calls.append((method, params, timeout))
        if method in self.results:
            value = self.results[method]
            if isinstance(value, Exception):
                raise value
            return value
        raise AssertionError(f"unexpected method {method}")


class GroupBotMethodTest(TestCase):
    def setUp(self):
        self.client = RecordingClient({
            "getMe": {"id": 10, "is_bot": True, "username": "demo_bot"},
            "getChat": {"id": -1001, "type": "supergroup", "title": "Координация"},
            "getChatAdministrators": [{"status": "administrator", "user": {"id": 10, "is_bot": True}}],
            "getChatMember": {"status": "administrator", "user": {"id": 10},
                              "can_invite_users": True, "can_restrict_members": True},
            "createChatInviteLink": {"invite_link": "https://t.me/+abc"},
            "revokeChatInviteLink": True,
            "banChatMember": True,
            "unbanChatMember": True,
            "approveChatJoinRequest": True,
            "declineChatJoinRequest": True,
            "restrictChatMember": True,
        })
        self.bot = GroupBot(self.client)

    def test_methods_use_client_call(self):
        self.assertEqual(self.bot.get_me()["id"], 10)
        self.bot.get_chat(-1001)
        self.bot.get_chat_administrators(-1001)
        self.bot.get_chat_member(-1001, 42)
        self.bot.create_chat_invite_link(-1001)
        self.bot.revoke_chat_invite_link(-1001, "https://t.me/+abc")
        self.bot.ban_chat_member(-1001, 42)
        self.bot.unban_chat_member(-1001, 42)
        self.bot.approve_chat_join_request(-1001, 42)
        self.bot.decline_chat_join_request(-1001, 42)
        self.bot.restrict_chat_member(-1001, 42, {"can_send_messages": False})
        names = [name for name, *_ in self.client.calls]
        self.assertEqual(names, [
            "getMe", "getChat", "getChatAdministrators", "getChatMember",
            "createChatInviteLink", "revokeChatInviteLink", "banChatMember",
            "unbanChatMember", "approveChatJoinRequest", "declineChatJoinRequest",
            "restrictChatMember",
        ])
        self.assertNotIn("getUpdates", names)
        self.assertEqual(
            self.client.calls[4][1],
            {"chat_id": -1001, "creates_join_request": True},
        )

    def test_rejects_private_chat_id(self):
        with self.assertRaises(ValidationError):
            self.bot.get_chat(42)

    def test_inspect_requires_admin_rights(self):
        inspection = self.bot.require_bindable(-1001)
        self.assertTrue(inspection.bindable)
        self.assertEqual(inspection.title, "Координация")
        self.client.results["getChatMember"] = {
            "status": "administrator", "user": {"id": 10},
            "can_invite_users": False, "can_restrict_members": True,
        }
        with self.assertRaisesRegex(ValidationError, "can_invite_users"):
            self.bot.require_bindable(-1001)

    def test_member_without_admin_cannot_bind(self):
        self.client.results["getChatMember"] = {"status": "member", "user": {"id": 10}}
        self.client.results["getChatAdministrators"] = []
        with self.assertRaisesRegex(ValidationError, "administrators"):
            self.bot.require_bindable(-1001)

    def test_private_chat_type_is_rejected(self):
        self.client.results["getChat"] = {"id": -1001, "type": "private", "title": "User"}
        with self.assertRaisesRegex(ValidationError, "supergroup"):
            self.bot.require_bindable(-1001)

    def test_missing_restrict_right(self):
        self.client.results["getChatMember"] = {
            "status": "administrator", "user": {"id": 10},
            "can_invite_users": True, "can_restrict_members": False,
        }
        with self.assertRaisesRegex(ValidationError, "can_restrict_members"):
            self.bot.require_bindable(-1001)

    def test_creator_is_bindable(self):
        self.client.results["getChatMember"] = {"status": "creator", "user": {"id": 10}}
        self.client.results["getChatAdministrators"] = [{"status": "creator", "user": {"id": 10}}]
        self.assertTrue(self.bot.require_bindable(-1001).bindable)

    def test_telegram_errors_propagate(self):
        self.client.results["getMe"] = TelegramError(401)
        with self.assertRaises(TelegramError):
            self.bot.get_me()

    def test_wraps_existing_telegram_client(self):
        client = TelegramClient("123:synthetic")
        client.call = Mock(return_value={"id": 10, "username": "demo_bot"})
        self.assertEqual(GroupBot(client).get_me()["username"], "demo_bot")
        client.call.assert_called_once_with("getMe")

    def test_set_chat_permissions_uses_client_call(self):
        self.client.results["setChatPermissions"] = True
        permissions = {"can_send_messages": False, "can_invite_users": False}
        self.bot.set_chat_permissions(-1001, permissions)
        self.assertEqual(self.client.calls[-1][0], "setChatPermissions")
        self.assertEqual(self.client.calls[-1][1], {"chat_id": -1001, "permissions": permissions})
        self.assertNotIn("getUpdates", [name for name, *_ in self.client.calls])
        self.assertNotIn("deleteChatHistory", [name for name, *_ in self.client.calls])


class TokenTest(TestCase):
    def test_env_then_config(self):
        self.assertEqual(
            telegram_token({"telegram_token_env": "BOT"}, environ={"BOT": "123:from-env"}),
            "123:from-env",
        )
        self.assertEqual(
            telegram_token({"telegram_token": "123:from-config"}, environ={}),
            "123:from-config",
        )
        with self.assertRaises(ValueError):
            telegram_token({}, environ={})
