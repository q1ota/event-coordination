"""Operator CLI for Telegram group inspection and binding. Does not poll getUpdates."""

import argparse
import json
import logging
import os
from pathlib import Path

from ..bot.storage import BotStore
from ..bot.telegram import TelegramClient, TelegramError
from ..errors import Conflict, NotFound, ValidationError
from ..identity.chat_access import ChatAccessService, U1EventMembership
from ..identity.directory import SQLiteIdentityDirectory
from ..identity.policy import AgePolicy
from ..identity.registration import RegistrationService
from ..identity.repository import IdentityRepository
from ..storage import Store
from .archive import ArchiveService
from .bind import ChatBinder
from .delivery import ReportDeliveryService
from .reconcile import MembershipReconciler
from .reminders import ReminderPolicy, ReminderScheduler
from .revocation import MembershipRevocation
from .store import ChatStore
from .telegram import GroupBot
from .token import telegram_token


def load_config(path):
    with path.open(encoding="utf-8-sig") as stream:
        return json.load(stream)


def telegram_chat_id(value):
    try:
        chat_id = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("chat_id must be an integer") from exc
    if chat_id >= 0:
        raise argparse.ArgumentTypeError("Telegram group chat_id must be negative")
    return chat_id


def _client(args, config):
    if args.client is not None:
        return args.client
    return TelegramClient(telegram_token(config, environ=args.environ))


def _store(data_dir: Path) -> ChatStore:
    data_dir.mkdir(parents=True, exist_ok=True)
    return ChatStore(data_dir / "chats.sqlite")


def cmd_init(args, _config):
    store = _store(args.data_dir)
    print(f"Реестр чатов готов: {store.path}")
    return 0


def cmd_inspect(args, config):
    inspection = GroupBot(_client(args, config)).require_bindable(args.chat_id)
    print(
        f"Бот @{inspection.username or inspection.bot_id} может быть привязан к "
        f"{inspection.title} ({inspection.chat_id}, {inspection.chat_type}, {inspection.status})."
    )
    return 0


def cmd_bind(args, config):
    binder = ChatBinder(_store(args.data_dir), GroupBot(_client(args, config)))
    binding = binder.bind(kind=args.kind, scope_id=args.scope_id, chat_id=args.chat_id)
    state = "уже привязан" if not binding["created"] else "привязан"
    print(
        f"Чат {binding['title']} ({binding['telegram_chat_id']}) {state} как "
        f"{binding['kind']}:{binding['scope_id'] or '(coordination)'}."
    )
    return 0


def cmd_list(args, _config):
    rows = _store(args.data_dir).list_bindings()
    if not rows:
        print("Привязанных групп нет.")
        return 0
    for row in rows:
        scope = row["scope_id"] or "(coordination)"
        print(f"{row['kind']}:{scope} -> {row['telegram_chat_id']} {row['title']}")
    return 0


def _reconciler(args, config) -> MembershipReconciler:
    store = _store(args.data_dir)
    bot = GroupBot(_client(args, config))
    repo = IdentityRepository(args.data_dir / "identity.sqlite", age_policy=AgePolicy())
    access = ChatAccessService(repo, event_member=U1EventMembership(Store(args.data_dir / "events.sqlite")))
    revocation = MembershipRevocation(store, access, bot, RegistrationService(repo))
    return MembershipReconciler(store, access, revocation, interval=0)


def cmd_reconcile(args, config):
    if type(args.interval) is not int or args.interval < 0:
        raise ValueError("interval must be a nonnegative integer")
    rows = _reconciler(args, config).reconcile()
    kept = sum(1 for row in rows if row["action"] == "keep")
    revoked = sum(1 for row in rows if row["action"] == "revoke")
    print(f"Сверка завершена: {len(rows)} проверок, {revoked} отзывов, {kept} сохранено.")
    if args.interval:
        from time import sleep
        while True:
            sleep(args.interval)
            rows = _reconciler(args, config).reconcile()
            print(f"Сверка завершена: {len(rows)} проверок.")
    return 0


def _scheduler(args, config) -> ReminderScheduler:
    data_dir = args.data_dir
    ages = AgePolicy()
    repo = IdentityRepository(data_dir / "identity.sqlite", age_policy=ages)
    domain = Store(data_dir / "events.sqlite")
    reminders = config.get("reminders", {}) if isinstance(config, dict) else {}
    return ReminderScheduler(
        _store(data_dir), domain, SQLiteIdentityDirectory(repo), RegistrationService(repo),
        _client(args, config), policy=ReminderPolicy.from_mapping(reminders), interval=0,
        event_member=U1EventMembership(domain),
    )


def cmd_remind(args, config):
    rows = _scheduler(args, config).run()
    sent = sum(1 for row in rows if row["status"] == "succeeded")
    print(f"Напоминания: {len(rows)} обработано, {sent} доставлено.")
    return 0


def _delivery(args, config) -> ReportDeliveryService:
    data_dir = args.data_dir
    retention = config.get("draft_retention_days", 30) if isinstance(config, dict) else 30
    if type(retention) is not int or retention < 1:
        retention = 30
    return ReportDeliveryService(
        _store(data_dir),
        BotStore(data_dir / "bot.sqlite", retention_days=retention),
        Store(data_dir / "events.sqlite"),
        _client(args, config),
        interval=0,
    )


def cmd_deliver_reports(args, config):
    rows = _delivery(args, config).run()
    sent = sum(1 for row in rows if row["status"] == "succeeded")
    print(f"Отчёты: {len(rows)} обработано, {sent} доставлено.")
    return 0


def cmd_resolve_report_delivery(args, config):
    action = "confirm" if args.confirm else "retry"
    row = _delivery(args, config).resolve(args.event_id, action=action)
    if action == "confirm":
        print(
            f"Доставка {row['event_id']} отмечена успешной вручную. "
            "Bot API не вызывался: наличие сообщения в координационном чате не проверено."
        )
    else:
        print(
            f"Доставка {row['event_id']} разрешена к повторной отправке незавершённых частей. "
            "Telegram не гарантирует идемпотентность: если предыдущий запрос уже принят, "
            "повтор может создать дубль. Перед --retry проверьте координационный чат."
        )
    return 0


def _archive(args, config) -> ArchiveService:
    data_dir = args.data_dir
    retention = config.get("draft_retention_days", 30) if isinstance(config, dict) else 30
    if type(retention) is not int or retention < 1:
        retention = 30
    return ArchiveService(
        _store(data_dir),
        BotStore(data_dir / "bot.sqlite", retention_days=retention),
        Store(data_dir / "events.sqlite"),
        GroupBot(_client(args, config)),
        interval=0,
    )


def cmd_archive_chats(args, config):
    rows = _archive(args, config).run()
    done = sum(1 for row in rows if row["status"] == "archived")
    waiting = sum(1 for row in rows if row["status"] == "awaiting_operator")
    print(f"Архив: {len(rows)} обработано, {done} закрыто, {waiting} ждут оператора.")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description="U4 Telegram group adapter")
    parser.add_argument("--config", type=Path, help="Optional JSON; do not store the bot token in Git")
    parser.add_argument("--data-dir", default=Path("data"), type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Create chats.sqlite without contacting Telegram")
    inspect = sub.add_parser("inspect", help="Check bot rights in a group without saving a binding")
    inspect.add_argument("--chat-id", type=telegram_chat_id, required=True,
                         help="Negative supergroup id, e.g. --chat-id=-100123")
    bind = sub.add_parser("bind", help="Verify bot rights and bind a group to an internal object")
    bind.add_argument("--kind", required=True, choices=("coordination", "territory", "council", "event"))
    bind.add_argument("--scope-id", default="", help="Empty for coordination; territory, direction or event id otherwise")
    bind.add_argument("--chat-id", type=telegram_chat_id, required=True,
                      help="Negative supergroup id, e.g. --chat-id=-100123")
    sub.add_parser("list", help="Show bindings in chats.sqlite")
    reconcile = sub.add_parser("reconcile", help="Compare known members with U2 access; does not poll getUpdates")
    reconcile.add_argument(
        "--interval", type=int, default=0,
        help="Repeat every N seconds in this process; 0 runs once. Does not call getUpdates",
    )
    sub.add_parser("remind", help="Send due task reminders privately; does not poll getUpdates")
    sub.add_parser(
        "deliver-reports",
        help="Send completed event reports to the coordination chat; does not poll getUpdates",
    )
    resolve_delivery = sub.add_parser(
        "resolve-report-delivery",
        help="Manually resolve an unknown report delivery; does not poll getUpdates",
    )
    resolve_delivery.add_argument("--event-id", required=True, help="Internal event id")
    resolve_choice = resolve_delivery.add_mutually_exclusive_group(required=True)
    resolve_choice.add_argument(
        "--retry", action="store_true",
        help="Retry unfinished parts; confirmed photos are not resent. Telegram has no "
             "idempotency: a retry may duplicate a message. Check the coordination chat first",
    )
    resolve_choice.add_argument(
        "--confirm", action="store_true",
        help="Mark succeeded without sending. Does not call Telegram to verify the message exists",
    )
    sub.add_parser(
        "archive-chats",
        help="Lock completed event working chats; does not poll getUpdates",
    )
    return parser


def main(argv=None, *, client=None, environ=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.client = client
    args.environ = os.environ if environ is None else environ
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    commands = {
        "init": cmd_init, "inspect": cmd_inspect, "bind": cmd_bind, "list": cmd_list,
        "reconcile": cmd_reconcile, "remind": cmd_remind, "deliver-reports": cmd_deliver_reports,
        "resolve-report-delivery": cmd_resolve_report_delivery, "archive-chats": cmd_archive_chats,
    }
    try:
        config = load_config(args.config) if args.config else {}
        if args.config is not None and not isinstance(config, dict):
            raise ValueError("Config must be a JSON object")
        return commands[args.command](args, config)
    except TelegramError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, TypeError, ValueError, Conflict, NotFound, ValidationError) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        print("\nОстановлено.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
