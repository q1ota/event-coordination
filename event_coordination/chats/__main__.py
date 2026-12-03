"""Operator CLI for Telegram group inspection and binding. Does not poll getUpdates."""

import argparse
import json
import logging
import os
from pathlib import Path

from ..bot.telegram import TelegramClient, TelegramError
from ..errors import Conflict, ValidationError
from .bind import ChatBinder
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
    return parser


def main(argv=None, *, client=None, environ=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    args.client = client
    args.environ = os.environ if environ is None else environ
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    commands = {"init": cmd_init, "inspect": cmd_inspect, "bind": cmd_bind, "list": cmd_list}
    try:
        config = load_config(args.config) if args.config else {}
        if args.config is not None and not isinstance(config, dict):
            raise ValueError("Config must be a JSON object")
        return commands[args.command](args, config)
    except TelegramError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, KeyError, TypeError, ValueError, Conflict, ValidationError) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        print("\nОстановлено.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
