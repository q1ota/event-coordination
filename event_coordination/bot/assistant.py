"""Dispatch authenticated private updates into resumable Telegram dialogs."""
import json
import re

from ..errors import Conflict, Forbidden, NotFound, ValidationError
from ..identity.models import RegistrationStatus
from . import enrollment
from .dialog import Dialog
from .forms import CATALOG_FIELDS, FormInputError
from .model import Reply
from .work import Work


class Assistant:
    def __init__(self, *, store, gateway, ages, texts, events, members, tasks, chat_access, chats,
                 username="", review_enabled=False):
        self.store = store
        self.gateway = gateway
        self.ages = ages
        self.enrollment = enrollment.Enrollment(gateway, ages, texts, username=username)
        self.work = Work(self, events, members, tasks, chat_access, chats, review_enabled=review_enabled)

    def handle(self, incoming):
        """The caller supplies a private update and its authenticated Telegram sender."""
        if type(incoming.sender) is not int or not 0 < incoming.sender < 2**63 or not incoming.key:
            raise ValueError("Authenticated sender and update key are required")
        with self.store.transaction() as db:
            row = self.store.load(db, incoming.sender)
            if row is not None and row["last_update"] == incoming.key:
                return Reply("Это действие уже обработано. Используйте /start, чтобы продолжить.")
            state = json.loads(row["state"]) if row else {}
            dialog = Dialog(self, db, incoming, state)
            try:
                reply = self.dispatch(dialog)
            except (Forbidden, PermissionError):
                reply = dialog.home("Действие недоступно. Проверьте допуск или актуальность ссылки.")
            except NotFound:
                reply = self.retry(dialog, "Объект недоступен. Проверьте код или откройте актуальный список.")
            except Conflict as exc:
                reply = self.handle_conflict(dialog, exc)
            except FormInputError as exc:
                reply = self.retry(dialog, str(exc))
            except ValidationError:
                reply = self.retry(dialog, "Проверьте формат и длину значения.")
            except ValueError:
                reply = self.retry(dialog, "Операция пока недоступна. Проверьте данные и состояние заявки.")
            self.store.save(db, incoming.sender, state, incoming.key)
            return reply

    def dispatch(self, d):
        incoming = d.incoming
        if incoming.callback:
            data = d.state.get("actions", {}).get(incoming.callback)
            if data is None:
                return Reply("Эта кнопка устарела. Используйте последнее меню или /start.")
            action, *args = data
            if action == "cancel":
                return d.home("Действие отменено.")
            if action == "home":
                return d.home()
            if action.startswith("form_"):
                return d.form_action(action, *args)
            if action in enrollment.ACTIONS:
                return self.enrollment.action(d, action, args)
            return self.work.action(d, action, args)
        text = incoming.text.strip()
        command, _, payload = text.partition(" ")
        command = command.split("@", 1)[0]
        if command == "/start" and payload:
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", payload):
                raise FormInputError("Ссылка недействительна.")
            return self.enrollment.parent_open(d, payload)
        if command == "/start" and "parent" in d.state:
            return self.enrollment.parent_screen(d)
        if command == "/start" and "form" in d.state:
            return d.show_form("Продолжим заполнение.")
        if command in {"/cancel", "/menu", "/start"}:
            return d.home("Действие отменено." if command == "/cancel" else "")
        if command == "/profile":
            d.state.clear()
            return self.enrollment.profile(d)
        if "form" in d.state:
            return d.form_input()
        if "parent" in d.state:
            return self.enrollment.parent_screen(d)
        return d.home()

    @staticmethod
    def retry(d, notice):
        if "form" in d.state:
            try:
                return d.show_form(notice)
            except (Forbidden, NotFound, PermissionError):
                pass
        return d.home(notice)

    def handle_conflict(self, d, exc):
        form = d.state.get("form")
        notice = {
            "Resolve outstanding tasks or explicitly cancel them with a reason":
                "Остались открытые задания. Закройте их или выберите завершение с отменой заданий.",
            "An active event participant is required": "Задание можно назначить только активному участнику.",
            "A report already exists": "Итоговый отчёт уже сохранён.",
            "Participation already exists": "Заявка уже подана или участие подтверждено.",
            "Participant already active or invited": "Участник уже участвует или получил приглашение.",
        }.get(str(exc), "Действие недоступно в текущем состоянии. Проверьте карточку.")
        if form is not None:
            try:
                notice = self.work.refresh_form(d, form) or notice
            except (Forbidden, NotFound, PermissionError):
                return d.home(notice)
        return self.retry(d, notice)

    def catalogs(self, field):
        if field.key in CATALOG_FIELDS:
            return self.gateway.registration_catalogs()
        return {}, {}

    def check_form(self, d, form):
        if form["name"] == "registration":
            profile = self.gateway.get_my_profile(d.sender)
            if profile.status != RegistrationStatus.DRAFT or profile.user_id != form["context"]["id"]:
                raise Forbidden("Registration is not editable")
        else:
            self.work.check_form(d, form)

    def submit(self, d, form):
        if form["name"] == "registration":
            self.check_form(d, form)
            return self.enrollment.save_profile(d, form["values"])
        return self.work.submit(d, form)
