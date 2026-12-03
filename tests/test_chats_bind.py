from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from event_coordination.chats.__main__ import main
from event_coordination.chats.bind import ChatBinder
from event_coordination.chats.store import ChatStore
from event_coordination.chats.telegram import GroupBot
from event_coordination.errors import Conflict, ValidationError
from tests.test_chats_telegram import RecordingClient


def admin_client(chat_id=-1001, title="Координация"):
    return RecordingClient({
        "getMe": {"id": 10, "is_bot": True, "username": "demo_bot"},
        "getChat": {"id": chat_id, "type": "supergroup", "title": title},
        "getChatAdministrators": [{"status": "administrator", "user": {"id": 10, "is_bot": True}}],
        "getChatMember": {"status": "administrator", "user": {"id": 10},
                          "can_invite_users": True, "can_restrict_members": True},
    })


class ChatBindTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "chats.sqlite"
        self.store = ChatStore(self.path)

    def binder(self, client=None):
        return ChatBinder(self.store, GroupBot(client or admin_client()))

    def test_bind_persists_and_is_idempotent(self):
        first = self.binder().bind(kind="coordination", scope_id="", chat_id=-1001)
        self.assertTrue(first["created"])
        self.assertEqual(first["telegram_chat_id"], -1001)
        second = self.binder().bind(kind="coordination", scope_id="", chat_id=-1001)
        self.assertFalse(second["created"])
        self.assertEqual(len(self.store.list_bindings()), 1)
        self.assertEqual(self.store.get("coordination", "")["title"], "Координация")

    def test_same_object_different_chat_conflicts(self):
        self.binder().bind(kind="coordination", scope_id="", chat_id=-1001)
        other = admin_client(-1002, "Другая")
        with self.assertRaises(Conflict):
            self.binder(other).bind(kind="coordination", scope_id="", chat_id=-1002)

    def test_same_chat_different_object_conflicts(self):
        self.binder().bind(kind="territory", scope_id="kazan", chat_id=-1001)
        with self.assertRaises(Conflict):
            self.binder().bind(kind="council", scope_id="education", chat_id=-1001)

    def test_bind_checks_rights_before_write(self):
        client = admin_client()
        client.results["getChatMember"] = {
            "status": "administrator", "user": {"id": 10},
            "can_invite_users": True, "can_restrict_members": False,
        }
        with self.assertRaises(ValidationError):
            self.binder(client).bind(kind="coordination", scope_id="", chat_id=-1001)
        self.assertEqual(self.store.list_bindings(), [])

    def test_cli_bind_and_repeat(self):
        folder = Path(self.path).parent
        client = admin_client()
        self.assertEqual(
            main(
                ["--data-dir", str(folder), "bind", "--kind", "coordination",
                 "--scope-id", "", "--chat-id=-1001"],
                client=client,
            ),
            0,
        )
        self.assertEqual(
            main(
                ["--data-dir", str(folder), "bind", "--kind", "coordination",
                 "--chat-id=-1001"],
                client=client,
            ),
            0,
        )
        self.assertEqual(len(ChatStore(folder / "chats.sqlite").list_bindings()), 1)
        self.assertEqual(main(["--data-dir", str(folder), "list"], client=client), 0)

    def test_cli_inspect_does_not_write(self):
        folder = Path(self.path).parent
        self.assertEqual(
            main(["--data-dir", str(folder), "inspect", "--chat-id=-1001"], client=admin_client()),
            0,
        )
        self.assertEqual(ChatStore(folder / "chats.sqlite").list_bindings(), [])

    def test_cli_init_without_token(self):
        folder = Path(self.path).parent / "empty"
        self.assertEqual(main(["--data-dir", str(folder), "init"], environ={}), 0)
        self.assertTrue((folder / "chats.sqlite").is_file())

    def test_cli_refuses_missing_token_without_injected_client(self):
        with self.assertRaises(SystemExit):
            main(
                ["--data-dir", str(self.path.parent), "inspect", "--chat-id=-1001"],
                environ={},
            )
