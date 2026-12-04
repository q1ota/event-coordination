"""Background-task settings actually read by the U3 process and U4 schedulers."""

from dataclasses import dataclass, field

from .reminders import ReminderPolicy


def _nonnegative_int(value, field: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{field} must be a nonnegative integer")
    return value


@dataclass(frozen=True)
class BackgroundSettings:
    reconcile_interval_seconds: int = 3600
    report_delivery_interval_seconds: int = 60
    chat_archive_interval_seconds: int = 60
    reminder_interval_seconds: int = 60
    reminder_policy: ReminderPolicy = field(default_factory=ReminderPolicy)


def load_background_settings(config) -> BackgroundSettings:
    """Read U4 tick intervals and reminder thresholds. Missing keys keep code defaults."""
    config = config if isinstance(config, dict) else {}
    reminders = config.get("reminders", {})
    if reminders is None:
        reminders = {}
    if not isinstance(reminders, dict):
        raise ValueError("reminders must be a JSON object")
    reminder_map = reminders
    return BackgroundSettings(
        reconcile_interval_seconds=_nonnegative_int(
            config.get("reconcile_interval_seconds", 3600),
            "reconcile_interval_seconds",
        ),
        report_delivery_interval_seconds=_nonnegative_int(
            config.get("report_delivery_interval_seconds", 60),
            "report_delivery_interval_seconds",
        ),
        chat_archive_interval_seconds=_nonnegative_int(
            config.get("chat_archive_interval_seconds", 60),
            "chat_archive_interval_seconds",
        ),
        reminder_interval_seconds=_nonnegative_int(
            reminder_map.get("interval_seconds", 60),
            "reminders.interval_seconds",
        ),
        reminder_policy=ReminderPolicy.from_mapping(reminder_map),
    )
