import argparse
import json
import logging
import os
from pathlib import Path

from ..contracts import CompletionEvidence
from ..events import EventService
from ..identity.admission import AdmissionPolicy
from ..identity.chat_access import ChatAccessService, ChatKind, U1EventMembership
from ..identity.directory import SQLiteIdentityDirectory
from ..identity.gateway import IdentityGateway
from ..identity.policy import AgePolicy
from ..identity.registration import RegistrationService
from ..identity.repository import IdentityRepository
from ..participation import ParticipationService
from ..storage import Store
from ..tasks import TaskService
from .assistant import Assistant
from .model import Chat, ConfiguredChats, ConsentText
from .storage import BotStore
from .telegram import TelegramClient, TelegramError, poll


class ReportCompletion:
    def __init__(self, store, delivery):
        self.store = store
        self.delivery = delivery

    def get(self, event_id):
        intake = self.store.get(event_id)
        if self.delivery is None or not intake.report_id:
            return intake
        confirmed = self.delivery.get(event_id)
        if confirmed.report_id != intake.report_id:
            return CompletionEvidence(intake.report_id)
        return confirmed


def load_config(path):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def setup(config, data_dir, *, username="", chats=None, confirmed_access=None, delivery=None):
    """Compose U1/U2/U3. An installed U4 can pass live chat and completion adapters."""
    ages = AgePolicy(**config.get("ages", {}))
    review_enabled = config.get("review_enabled", False)
    if type(review_enabled) is not bool:
        raise ValueError("review_enabled must be a boolean")
    texts = {kind: ConsentText(**row) for kind, row in config["consents"].items()}
    for kind in ("rules", "personal_data", "parental"):
        doc = texts[kind]
        if not isinstance(doc.version, str) or not doc.version.strip() or len(doc.version) > 100:
            raise ValueError("A consent version is required (up to 100 characters)")
        if not isinstance(doc.text, str) or not doc.text.strip():
            raise ValueError("The full text for each consent is required")
    policy = AdmissionPolicy(ages.parental_consent_age, texts["rules"].version,
                             texts["personal_data"].version, texts["parental"].version)
    retention = config.get("draft_retention_days", 30)
    if type(retention) is not int or retention < 1:
        raise ValueError("draft_retention_days must be a positive integer")
    if chats is None:
        entries = tuple(Chat(kind=ChatKind(row["kind"]), scope_id=row["scope_id"], title=row["title"])
                        for row in config.get("chats", ()))
        if any(not isinstance(chat.title, str) or not chat.title.strip() or not isinstance(chat.scope_id, str)
               or chat.scope_id != chat.scope_id.strip()
               or bool(chat.scope_id) == (chat.kind == ChatKind.COORDINATION) for chat in entries):
            raise ValueError("Invalid chat title or scope")
        if len({(chat.kind, chat.scope_id) for chat in entries}) != len(entries):
            raise ValueError("Duplicate chat")
        chats = ConfiguredChats(entries)

    data_dir.mkdir(parents=True, exist_ok=True)
    repository = IdentityRepository(data_dir / "identity.sqlite", age_policy=ages)
    enrollment = RegistrationService(repository)
    for territory in config.get("territories", ()):
        enrollment.add_territory(territory["id"], territory["region"], territory["locality"])
    for direction in config.get("directions", ()):
        enrollment.add_direction(direction["id"], direction["name"])
    gateway = IdentityGateway(repository, policy=policy, review_enabled=review_enabled)
    if not all(gateway.registration_catalogs()):
        raise ValueError("At least one territory and one direction are required")
    directory = SQLiteIdentityDirectory(repository)
    domain = Store(data_dir / "events.sqlite")
    store = BotStore(data_dir / "bot.sqlite", retention_days=retention)
    return Assistant(
        store=store, gateway=gateway, ages=ages, texts=texts, username=username,
        review_enabled=review_enabled, events=EventService(domain, directory, ReportCompletion(store, delivery)),
        members=ParticipationService(domain, directory), tasks=TaskService(domain, directory),
        chat_access=ChatAccessService(repository, event_member=U1EventMembership(domain),
                                      confirmed_access=confirmed_access), chats=chats,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description="U3 private Telegram assistant")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--data-dir", default=Path("data"), type=Path)
    parser.add_argument("--check-config", action="store_true", help="Initialize SQLite without contacting Telegram")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        if args.check_config:
            setup(config, args.data_dir)
            print("Настройки проверены. SQLite готова.")
            return 0
        client = TelegramClient(os.environ.get("TELEGRAM_BOT_TOKEN", ""))
        info = client.call("getMe")
        assistant = setup(config, args.data_dir, username=info["username"])
        logging.info("Бот @%s запущен. Ctrl+C для остановки.", info["username"])
        poll(client, assistant, info["id"])
    except TelegramError as exc:
        detail = " Остановите другой polling-процесс или отключите webhook." if exc.status == 409 else ""
        parser.exit(1, f"{exc}.{detail}\n")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(1, f"Ошибка конфигурации или запуска: {exc}\n")
    except KeyboardInterrupt:
        print("\nБот остановлен.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
