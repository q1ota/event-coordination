from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from event_coordination.bot.__main__ import load_config, setup
from event_coordination.bot.model import Chat, ConfiguredChats
from event_coordination.bot.telegram import TelegramError
from event_coordination.chats.directory import BoundChatDirectory
from event_coordination.errors import NotFound
from event_coordination.chats.store import ChatStore
from event_coordination.chats.telegram import GroupBot
from event_coordination.events import EventService
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatAccessService, ChatKind, U1EventMembership
from event_coordination.identity.directory import SQLiteIdentityDirectory
from event_coordination.identity.gateway import IdentityGateway
from event_coordination.identity.models import Role
from event_coordination.identity.policy import AgePolicy
from event_coordination.identity.registration import RegistrationService
from event_coordination.identity.repository import IdentityRepository
from event_coordination.storage import Store
from tests.test_chats_telegram import RecordingClient


class BoundChatDirectoryTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = IdentityRepository(self.root / "identity.sqlite", age_policy=AgePolicy())
        policy = AdmissionPolicy(16, "v1", "v1", "v1")
        registration = RegistrationService(self.repo)
        registration.add_territory("kazan", "Tatarstan", "Kazan")
        registration.add_direction("education", "Education")
        self.gateway = IdentityGateway(
            self.repo, policy=policy, review_enabled=True,
            grantable_roles=frozenset({Role.TERRITORY_COORDINATOR, Role.COUNCIL_REPRESENTATIVE}),
        )
        self.coordinator = self.pending(1001)
        BootstrapService(self.repo, policy=policy).initialize(1001, operator_ref="TEST", reason="Test")
        self.member = self.pending(1002)
        self.gateway.approve_registration(1001, target_id=self.member, reason="Test")
        self.events = Store(self.root / "events.sqlite")
        self.access = ChatAccessService(self.repo, event_member=U1EventMembership(self.events))
        self.store = ChatStore(self.root / "chats.sqlite")
        self.event_id = self._open_event()
        self._bind_all()
        self.client = RecordingClient({
            "getChatMember": {
                "status": "administrator", "user": {"id": 10},
                "can_invite_users": True, "can_restrict_members": True,
            },
            "createChatInviteLink": {
                "invite_link": "https://t.me/+allowed",
                "creates_join_request": True,
            },
        })
        self.directory = BoundChatDirectory(self.store, self.access, GroupBot(self.client))

    def pending(self, sender):
        user = self.gateway.start_registration(sender)
        self.gateway.update_my_profile(
            sender, display_name="Synthetic user", territory_id="kazan",
            birth_date=date(2000, 1, 1), interests=("education",), help_types=("organization",),
        )
        for kind in ("rules", "personal_data"):
            self.gateway.accept_my_consent(sender, consent_type=kind, version="v1")
        self.gateway.submit_my_registration(sender)
        return user.user_id

    def _open_event(self):
        identities = SQLiteIdentityDirectory(self.repo)
        events = EventService(self.events, identities)
        proposal = events.propose(
            self.member, "proposal", title="Seminar", place="Kazan",
            starts_at="2030-01-01T10:00:00+00:00", territory_id="kazan",
            direction_id="education", purpose="Test", needed_help="Test",
        )
        approved = events.approve(
            self.coordinator, "approve", proposal.resource_id,
            owner_id=self.member, expected_version=proposal.version,
        )
        return approved.resource_id

    def _bind_all(self):
        self.store.bind(
            kind="coordination", scope_id="", telegram_chat_id=-1001,
            title="Координация", bot_id=10,
        )
        self.store.bind(
            kind="territory", scope_id="kazan", telegram_chat_id=-1002,
            title="Казань", bot_id=10,
        )
        self.store.bind(
            kind="council", scope_id="education", telegram_chat_id=-1003,
            title="Образование", bot_id=10,
        )
        self.store.bind(
            kind="event", scope_id=self.event_id, telegram_chat_id=-1004,
            title="Семинар", bot_id=10,
        )

    def test_lists_four_registered_kinds(self):
        chats = self.directory.list_chats()
        kinds = {chat.kind for chat in chats}
        self.assertEqual(kinds, {ChatKind.COORDINATION, ChatKind.TERRITORY, ChatKind.COUNCIL, ChatKind.EVENT})
        by_kind = {chat.kind: chat for chat in chats}
        self.assertEqual(by_kind[ChatKind.COORDINATION].scope_id, "")
        self.assertEqual(by_kind[ChatKind.TERRITORY].scope_id, "kazan")
        self.assertEqual(by_kind[ChatKind.COUNCIL].scope_id, "education")
        self.assertEqual(by_kind[ChatKind.EVENT].scope_id, self.event_id)
        self.assertTrue(all(isinstance(chat, Chat) and chat.title for chat in chats))

    def test_unregistered_chats_are_absent(self):
        titles = {chat.title for chat in self.directory.list_chats()}
        self.assertNotIn("Координация (стенд)", titles)
        self.assertNotIn("missing", titles)
        with self.assertRaises(NotFound):
            self.store.get("territory", "other")
        self.assertFalse(any(chat.scope_id == "other" for chat in self.directory.list_chats()))

    def test_join_url_for_allowed_sender(self):
        chat = next(item for item in self.directory.list_chats() if item.kind == ChatKind.COORDINATION)
        url = self.directory.join_url(1001, chat)
        self.assertEqual(url, "https://t.me/+allowed")
        methods = [name for name, *_ in self.client.calls]
        self.assertEqual(methods, ["getChatMember", "createChatInviteLink"])
        self.assertNotIn("getUpdates", methods)
        self.assertEqual(
            self.client.calls[1][1],
            {"chat_id": -1001, "creates_join_request": True},
        )
        self.assertEqual(self._invite_flag(-1001), 1)

    def test_join_url_rejects_link_that_does_not_require_a_request(self):
        chat = next(item for item in self.directory.list_chats() if item.kind == ChatKind.COORDINATION)
        self.client.results["createChatInviteLink"] = {
            "invite_link": "https://t.me/+direct",
            "creates_join_request": False,
        }
        with self.assertRaises(ValueError) as caught:
            self.directory.join_url(1001, chat)
        self.assertIn("join request", str(caught.exception))
        self.assertNotIn("https://t.me/", str(caught.exception))
        self.assertEqual(self.store.list_active_invite_links(-1001), [])

    def test_join_url_rejects_link_without_join_request_field(self):
        chat = next(item for item in self.directory.list_chats() if item.kind == ChatKind.COORDINATION)
        self.client.results["createChatInviteLink"] = {"invite_link": "https://t.me/+missing"}
        with self.assertRaises(ValueError) as caught:
            self.directory.join_url(1001, chat)
        self.assertIn("join request", str(caught.exception))
        self.assertEqual(self.store.list_active_invite_links(-1001), [])

    def _invite_flag(self, chat_id):
        with self.store.transaction() as db:
            row = db.execute(
                "SELECT creates_join_request FROM invite_links WHERE telegram_chat_id=?",
                (chat_id,),
            ).fetchone()
        return None if row is None else row["creates_join_request"]

    def test_join_url_denied_without_access(self):
        chat = next(item for item in self.directory.list_chats() if item.kind == ChatKind.COORDINATION)
        self.assertIsNone(self.directory.join_url(1002, chat))
        self.assertEqual(self.client.calls, [])

    def test_join_url_unknown_chat(self):
        unknown = Chat(ChatKind.TERRITORY, "other", "Чужой")
        self.assertIsNone(self.directory.join_url(1001, unknown))
        self.assertEqual(self.client.calls, [])

    def test_join_url_telegram_error(self):
        chat = next(item for item in self.directory.list_chats() if item.kind == ChatKind.COORDINATION)
        self.client.results["createChatInviteLink"] = TelegramError(403)
        with self.assertRaises(ValueError):
            self.directory.join_url(1001, chat)
        self.assertEqual(self.store.list_active_invite_links(-1001), [])

    def test_event_member_receives_link_outsider_does_not(self):
        chat = next(item for item in self.directory.list_chats() if item.kind == ChatKind.EVENT)
        self.assertEqual(self.directory.join_url(1002, chat), "https://t.me/+allowed")
        self.assertIsNone(self.directory.join_url(1001, chat))

    def test_setup_uses_registry_when_bindings_exist(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        ChatStore(root / "chats.sqlite").bind(
            kind="coordination", scope_id="", telegram_chat_id=-1001,
            title="Координация", bot_id=10,
        )
        config = load_config(Path(__file__).resolve().parents[1] / "examples" / "u3_config.json")
        assistant = setup(config, root, group_bot=GroupBot(self.client))
        self.assertIsInstance(assistant.work.chats, BoundChatDirectory)
        titles = [chat.title for chat in assistant.work.chats.list_chats()]
        self.assertIn("Координация", titles)
        self.assertNotIn("Координация (стенд)", titles)

    def test_setup_keeps_configured_chats_when_registry_empty(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = load_config(Path(__file__).resolve().parents[1] / "examples" / "u3_config.json")
        assistant = setup(config, Path(folder.name))
        self.assertIsInstance(assistant.work.chats, ConfiguredChats)
        self.assertFalse((Path(folder.name) / "chats.sqlite").exists())
        self.assertEqual(
            [chat.title for chat in assistant.work.chats.list_chats()],
            ["Координация (стенд)", "Казань (стенд)", "Совет по образованию (стенд)"],
        )


class PollIsolationTest(TestCase):
    def test_private_poll_does_not_gain_a_second_get_updates(self):
        from inspect import getsource

        from event_coordination.bot.telegram import poll

        source = getsource(poll)
        self.assertEqual(source.count("getUpdates"), 1)
        self.assertIn("chat_join_request", source)
        self.assertIn("callback_query", source)
