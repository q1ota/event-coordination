import json
import logging
from inspect import getsource
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from event_coordination.bot import __main__ as bot_main
from event_coordination.bot.__main__ import load_config, setup
from event_coordination.bot.telegram import poll
from event_coordination.chats.__main__ import build_parser
from event_coordination.chats.reminders import ReminderPolicy
from event_coordination.chats.settings import load_background_settings
from event_coordination.chats.token import DEFAULT_TOKEN_ENV, telegram_token

ROOT = Path(__file__).resolve().parents[1]
U3_CONFIG = ROOT / "examples" / "u3_config.json"
U4_CONFIG = ROOT / "examples" / "u4_config.json"
GITIGNORE = ROOT / ".gitignore"


class BackgroundSettingsTest(TestCase):
    def test_missing_optional_keys_use_code_defaults(self):
        settings = load_background_settings({})
        self.assertEqual(settings.reconcile_interval_seconds, 3600)
        self.assertEqual(settings.report_delivery_interval_seconds, 60)
        self.assertEqual(settings.chat_archive_interval_seconds, 60)
        self.assertEqual(settings.reminder_interval_seconds, 60)
        self.assertEqual(settings.reminder_policy, ReminderPolicy())

    def test_example_u3_config_matches_code_defaults(self):
        config = load_config(U3_CONFIG)
        settings = load_background_settings(config)
        self.assertEqual(settings.reconcile_interval_seconds, 3600)
        self.assertEqual(settings.report_delivery_interval_seconds, 60)
        self.assertEqual(settings.chat_archive_interval_seconds, 60)
        self.assertEqual(settings.reminder_interval_seconds, 60)
        self.assertEqual(settings.reminder_policy.due_soon_hours, 24)
        self.assertEqual(settings.reminder_policy.overdue_after_hours, 0)
        self.assertEqual(settings.reminder_policy.owner_repeat_hours, 12)
        self.assertEqual(settings.reminder_policy.retry_base_seconds, 30)
        self.assertNotIn("telegram_token", config)
        self.assertNotIn("telegram_token_env", config)

    def test_explicit_intervals_are_loaded(self):
        settings = load_background_settings({
            "reconcile_interval_seconds": 10,
            "report_delivery_interval_seconds": 15,
            "chat_archive_interval_seconds": 20,
            "reminders": {
                "interval_seconds": 5,
                "due_soon_hours": 2,
                "overdue_after_hours": 1,
                "owner_repeat_hours": 3,
                "retry_base_seconds": 7,
            },
        })

        self.assertEqual(settings.reconcile_interval_seconds, 10)
        self.assertEqual(settings.report_delivery_interval_seconds, 15)
        self.assertEqual(settings.chat_archive_interval_seconds, 20)
        self.assertEqual(settings.reminder_interval_seconds, 5)
        self.assertEqual(settings.reminder_policy.due_soon_hours, 2)
        self.assertEqual(settings.reminder_policy.retry_base_seconds, 7)

    def test_zero_interval_disables_tick_without_error(self):
        settings = load_background_settings({
            "reconcile_interval_seconds": 0,
            "report_delivery_interval_seconds": 0,
            "chat_archive_interval_seconds": 0,
            "reminders": {"interval_seconds": 0},
        })

        self.assertEqual(settings.reconcile_interval_seconds, 0)
        self.assertEqual(settings.report_delivery_interval_seconds, 0)
        self.assertEqual(settings.chat_archive_interval_seconds, 0)
        self.assertEqual(settings.reminder_interval_seconds, 0)

    def test_invalid_values_are_rejected(self):
        with self.assertRaises(ValueError):
            load_background_settings({
                "report_delivery_interval_seconds": -1
            })

        with self.assertRaises(ValueError):
            load_background_settings({
                "chat_archive_interval_seconds": "60"
            })

        with self.assertRaises(ValueError):
            load_background_settings({
                "reconcile_interval_seconds": 1.5
            })

        with self.assertRaises(ValueError):
            load_background_settings({
                "reminders": []
            })

        with self.assertRaises(ValueError):
            load_background_settings({
                "reminders": {"interval_seconds": -2}
            })

        with self.assertRaises(ValueError):
            load_background_settings({
                "reminders": {"due_soon_hours": -1}
            })

        with self.assertRaises(ValueError):
            load_background_settings({
                "reminders": {"owner_repeat_hours": 0}
            })

    def test_minimal_example_config_initializes(self):
        config = load_config(U3_CONFIG)
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)

        assistant = setup(config, Path(folder.name))

        self.assertTrue(assistant.work.review_enabled)
        load_background_settings(config)

    def test_check_config_accepts_example(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)

        with patch("sys.stdout", StringIO()) as stdout:
            code = bot_main.main([
                "--config", str(U3_CONFIG),
                "--data-dir", folder.name,
                "--check-config",
            ])

        self.assertEqual(code, 0)
        self.assertIn("SQLite", stdout.getvalue())


class TokenSourceTest(TestCase):
    def test_assistant_reads_telegram_bot_token_from_environment(self):
        source = getsource(bot_main.main)

        self.assertIn(
            'os.environ.get("TELEGRAM_BOT_TOKEN"',
            source
        )

        self.assertNotIn("telegram_token(", source)

    def test_u4_cli_reads_env_then_local_json(self):
        self.assertEqual(
            DEFAULT_TOKEN_ENV,
            "TELEGRAM_BOT_TOKEN"
        )

        self.assertEqual(
            telegram_token(
                {"telegram_token_env": "BOT"},
                environ={"BOT": "123:from-env"},
            ),
            "123:from-env",
        )

        self.assertEqual(
            telegram_token(
                {"telegram_token": "123:from-config"},
                environ={},
            ),
            "123:from-config",
        )

        self.assertEqual(
            telegram_token(
                {
                    "telegram_token_env": "BOT",
                    "telegram_token": "123:from-config"
                },
                environ={"BOT": "123:from-env"},
            ),
            "123:from-env",
        )

        with self.assertRaises(ValueError) as caught:
            telegram_token({}, environ={})

        self.assertIn(
            "TELEGRAM_BOT_TOKEN",
            str(caught.exception)
        )

        self.assertNotIn("123:", str(caught.exception))

    def test_examples_do_not_contain_a_bot_token(self):
        u3 = json.loads(
            U3_CONFIG.read_text(encoding="utf-8")
        )

        u4 = json.loads(
            U4_CONFIG.read_text(encoding="utf-8")
        )

        self.assertNotIn("telegram_token", u3)

        self.assertEqual(
            u4,
            {"telegram_token_env": "TELEGRAM_BOT_TOKEN"}
        )

        self.assertNotRegex(
            U3_CONFIG.read_text(encoding="utf-8"),
            r"\d+:[A-Za-z0-9_-]{20,}"
        )

        self.assertNotRegex(
            U4_CONFIG.read_text(encoding="utf-8"),
            r"\d+:[A-Za-z0-9_-]{20,}"
        )

    def test_gitignore_keeps_local_token_and_sqlite_out_of_git(self):
        rules = GITIGNORE.read_text(encoding="utf-8")

        self.assertIn("u4.local.json", rules)
        self.assertIn("*.sqlite", rules)

    def test_startup_log_does_not_include_the_token(self):
        source = getsource(bot_main.main)

        self.assertIn(
            'logging.info("Бот @%s запущен',
            source
        )

        logged = source[source.index("logging.info"):]

        self.assertNotIn("TELEGRAM_BOT_TOKEN", logged)
        self.assertNotIn("telegram_token", logged)

        with self.assertLogs(level="INFO") as captured:
            logging.info(
                "Бот @%s запущен. Ctrl+C для остановки.",
                "DemoBot"
            )

        self.assertIn(
            "Бот @DemoBot запущен. Ctrl+C для остановки.",
            captured.output[-1]
        )

        self.assertNotIn(
            "123:",
            captured.output[-1]
        )

    def test_poll_has_a_single_getupdates(self):
        self.assertEqual(
            getsource(poll).count("getUpdates"),
            1
        )


class CliSurfaceTest(TestCase):
    def test_documented_commands_and_arguments_exist(self):
        parser = build_parser()
        commands = parser._subparsers._group_actions[0].choices

        self.assertEqual(
            set(commands),
            {
                "init",
                "inspect",
                "bind",
                "list",
                "reconcile",
                "remind",
                "deliver-reports",
                "resolve-report-delivery",
                "archive-chats",
            },
        )

        inspect = commands["inspect"]

        self.assertIn(
            "--chat-id",
            inspect._option_string_actions
        )

        bind = commands["bind"]

        self.assertIn(
            "--kind",
            bind._option_string_actions
        )

        self.assertIn(
            "--scope-id",
            bind._option_string_actions
        )

        self.assertIn(
            "--chat-id",
            bind._option_string_actions
        )

        reconcile = commands["reconcile"]

        self.assertEqual(
            reconcile._option_string_actions["--interval"].default,
            0
        )

        resolve = commands["resolve-report-delivery"]

        self.assertIn(
            "--event-id",
            resolve._option_string_actions
        )

        self.assertIn(
            "--retry",
            resolve._option_string_actions
        )

        self.assertIn(
            "--confirm",
            resolve._option_string_actions
        )

        retry_help = (
            resolve._option_string_actions["--retry"].help.lower()
        )

        confirm_help = (
            resolve._option_string_actions["--confirm"].help.lower()
        )

        self.assertIn("duplicate", retry_help)
        self.assertIn("does not call telegram", confirm_help)