"""Working menus and forms backed by U1 and the current U2 authorization."""
from urllib.parse import urlsplit

from ..errors import Conflict, Forbidden, NotFound, ValidationError
from ..identity.models import Role
from ..service import OPEN_TASK_STATES, WORKING_STATES
from .enrollment import RELATIONS
from .forms import format_datetime

EVENT_LABELS = {
    "submitted": "Ожидает решения координатора", "approved": "Утверждено",
    "preparing": "Подготовка", "ongoing": "Идёт", "completed": "Завершено",
    "archived": "В архиве", "rejected": "Отклонено", "cancelled": "Отменено",
}
TASK_LABELS = {
    "assigned": "Назначено", "in_progress": "Выполняется", "needs_help": "Нужна помощь",
    "done": "Выполнено", "cancelled": "Отменено",
}
MEMBER_LABELS = {
    "requested": "Заявка ожидает решения", "invited": "Вас пригласили",
    "active": "Вы участвуете", "rejected": "Заявка отклонена", "removed": "Участие прекращено",
}
MEMBER_ADMIN_LABELS = {
    "requested": "Ожидает решения", "invited": "Приглашение отправлено",
    "active": "Участвует", "rejected": "Заявка отклонена", "removed": "Участие прекращено",
}
MENU = (
    ("Мои мероприятия", "events"), ("Мои задания", "tasks"),
    ("Доступные чаты", "chats"), ("Вступить в мероприятие", "new_form", "join_code", {}),
    ("Предложить мероприятие", "new_form", "propose", {}),
    ("Обратиться к координатору", "new_form", "appeal", {}),
)
HOME = ("В меню", "home")
PAGE = 8

EVENT_COMMANDS = {
    "approve": "approve", "reject": "reject", "advance": "advance",
    "complete": "complete", "complete_cancel": "complete",
    "cancel_event": "cancel", "archive": "archive",
}
MEMBER_COMMANDS = {"join": "request_join", "invite": "invite",
                   "member_accept": "decide", "member_reject": "decide"}
TASK_COMMANDS = {"task_status", "task_help"}
REVIEW_FORMS = {"admit", "admission_reject", "parent_review_accept", "parent_review_reject"}


class Work:
    def __init__(self, bot, events, members, tasks, chat_access, chats, *, review_enabled):
        self.bot = bot
        self.events = events
        self.members = members
        self.tasks = tasks
        self.chat_access = chat_access
        self.chats = chats
        self.review_enabled = review_enabled

    def is_coordinator(self, sender):
        return any(assignment.role == Role.GENERAL_COORDINATOR
                   for assignment in self.bot.gateway.list_my_roles(sender))

    def require_coordinator(self, d):
        if not self.is_coordinator(d.sender):
            raise Forbidden("Coordination permission required")

    def managed_event(self, d, actor, event_id):
        event = self.events.get(actor, event_id)
        if event["owner_id"] != actor and not self.is_coordinator(d.sender):
            raise Forbidden("Event manager required")
        return event

    def menu(self, d, notice=""):
        options = list(MENU)
        if self.is_coordinator(d.sender):
            options.extend([("Предложения на рассмотрении", "proposals"), ("Обращения участников", "appeals")])
            if self.review_enabled:
                options.extend([("Анкеты на рассмотрении", "admissions"),
                                ("Согласия родителей", "parent_reviews")])
        options.append(("Мой профиль", "profile"))
        text = self.bot.enrollment.with_notice(notice, "Выберите действие.")
        return d.screen(text, options)

    def page(self, d, title, records, offset, action, *, empty, entry, args=()):
        buttons = [entry(row) for row in records[:PAGE]]
        if offset:
            buttons.append(("Предыдущая страница", action, *args, offset - PAGE))
        if len(records) > PAGE:
            buttons.append(("Следующая страница", action, *args, offset + PAGE))
        buttons.append(HOME)
        return d.screen(title if records else empty, buttons)

    def my_member(self, actor, event_id):
        try:
            return self.members.my_participation(actor, event_id)
        except NotFound:
            return None

    @staticmethod
    def form_button(label, name, item, **command):
        return (label, "new_form", name, {
            "id": item["id"], "version": item["version"], "summary": label + "?",
            "command": command,
        })

    def event_card(self, d, actor, event_id, notice=""):
        event = self.events.get(actor, event_id)
        status = event["status"]
        options = []
        details = [
            event["title"], EVENT_LABELS[status], f"Место — {event['place']}",
            f"Начало — {format_datetime(event['starts_at'])}", f"Цель — {event['purpose']}",
            f"Нужная помощь — {event['needed_help']}",
        ]
        if event["reason"]:
            details.append(f"Причина — {event['reason']}")
        member = self.my_member(actor, event_id)
        if member:
            details.append(MEMBER_LABELS[member["status"]])
            if member["reason"]:
                details.append(f"Причина — {member['reason']}")
            if member["status"] == "invited" and status in WORKING_STATES:
                options.append(self.form_button("Принять приглашение", "join", event))
        coordinator = self.is_coordinator(d.sender)
        if coordinator and status == "submitted":
            options.extend([self.form_button("Утвердить предложение", "approve", event),
                            self.form_button("Отклонить предложение", "reject", event)])
        if event["owner_id"] == actor or coordinator:
            if status in WORKING_STATES:
                details.append(f"Код для заявления на участие — {event_id}")
                options.extend([
                    ("Участники и заявки", "members", event_id),
                    ("Подобрать помощников", "candidates", event_id),
                    self.form_button("Пригласить по коду участника", "invite", event),
                    self.form_button("Назначить задание", "assign", event),
                ])
            if status != "submitted":
                options.append(("Задания мероприятия", "event_tasks", event_id))
            if status in {"approved", "preparing"}:
                label = "Начать подготовку" if status == "approved" else "Начать мероприятие"
                target = "preparing" if status == "approved" else "ongoing"
                options.append(self.form_button(label, "advance", event, status=target))
            if status == "ongoing":
                report = self.bot.store.get(event_id)
                details.append("Отчёт сохранён." if report.report_id else "Отчёт ещё не сохранён.")
                if not report.report_id:
                    options.append(self.form_button("Заполнить итоговый отчёт", "report", event))
                else:
                    options.extend([self.form_button("Завершить мероприятие", "complete", event),
                                    self.form_button("Завершить с отменой открытых заданий", "complete_cancel", event)])
            if status == "completed" and self.events.completion is not None:
                evidence = self.events.completion.get(event_id)
                if evidence.report_delivered and evidence.chat_archived:
                    options.append(self.form_button("Подтвердить архивирование", "archive", event))
                else:
                    details.append("Ожидаются доставка итогов и архивирование чата.")
            if status in WORKING_STATES or status == "submitted":
                options.append(self.form_button("Отменить мероприятие", "cancel_event", event))
        options.extend([("К списку мероприятий", "events"), HOME])
        return d.screen(self.bot.enrollment.with_notice(notice, "\n\n".join(details)), options)

    def task_card(self, d, actor, task_id, notice=""):
        task = self.tasks.get(actor, task_id)
        event = self.events.get(actor, task["event_id"])
        details = [task["title"], event["title"], TASK_LABELS[task["status"]],
                   f"Срок — {format_datetime(task['due_at'])}"]
        if task["note"]:
            details.append(f"Пояснение — {task['note']}")
        options = []
        if task["assignee_id"] == actor and task["status"] in OPEN_TASK_STATES and event["status"] in WORKING_STATES:
            for status in ("in_progress", "done"):
                if task["status"] != status:
                    options.append(self.form_button(TASK_LABELS[status], "task_status", task, status=status))
            options.append(self.form_button("Нужна помощь", "task_help", task, status="needs_help"))
        options.extend([("К списку заданий", "tasks"), HOME])
        return d.screen(self.bot.enrollment.with_notice(notice, "\n\n".join(details)), options)

    def join_screen(self, d, actor, event_id):
        member = self.my_member(actor, event_id)
        details = "Подать заявку на участие?"
        if member:
            status = member["status"]
            if status in {"requested", "active", "removed"}:
                notice = MEMBER_LABELS[status]
                if member["reason"]:
                    notice += f". Причина — {member['reason']}"
                return d.home(notice)
            if status == "invited":
                d.state.pop("form", None)
                return self.event_card(d, actor, event_id)
            details = f"Предыдущая заявка отклонена. Причина — {member['reason']}. Подать новую заявку?"
        version = self.members.join_version(actor, event_id)
        return d.begin("join", {"id": event_id, "version": version, "summary": details})

    def members_page(self, d, actor, event_id, offset=0):
        event = self.managed_event(d, actor, event_id)
        records = self.members.list_members(actor, event_id)
        rows = records[offset:offset + PAGE]
        options = []
        details = []
        for row in rows:
            person = self.events.directory.get(row["user_id"])
            name = person.display_name if person and person.active else "Участник"
            details.append(f"{name} · {MEMBER_ADMIN_LABELS[row['status']]}\nКод — {row['user_id']}")
            if row["status"] == "requested" and event["status"] in WORKING_STATES:
                options.append((f"Рассмотреть: {name}", "member", event_id, row["user_id"]))
        if offset:
            options.append(("Предыдущая страница", "members", event_id, offset - PAGE))
        if len(records) > offset + PAGE:
            options.append(("Следующая страница", "members", event_id, offset + PAGE))
        options.append(("К мероприятию", "event", event_id))
        return d.screen("\n\n".join(details) or "Список участников пуст.", options)

    def member_card(self, d, actor, event_id, user_id):
        event = self.managed_event(d, actor, event_id)
        rows = self.members.list_members(actor, event_id)
        if not any(row["user_id"] == user_id and row["status"] == "requested" for row in rows):
            return self.members_page(d, actor, event_id)
        person = self.events.directory.get(user_id)
        name = person.display_name if person and person.active else "Участник"
        return d.screen(f"Заявка на участие: {name}\nКод — {user_id}", [
            self.form_button("Принять участника", "member_accept", event, user_id=user_id, accept=True),
            self.form_button("Отклонить заявку", "member_reject", event, user_id=user_id, accept=False),
            ("К участникам", "members", event_id),
        ])

    def status_chat_list(self, d, actor, offset=0):
        chats = [chat for chat in self.chats.list_chats()
                 if self.chat_access.can_access(actor, chat.kind, chat.scope_id)]
        return self.page(d, "Доступные чаты", chats[offset:offset + PAGE + 1], offset, "chats",
                         empty="Нет привязанных чатов, доступных вам.",
                         entry=lambda row: (row.title, "chat", row.kind, row.scope_id))

    def open_chat(self, d, actor, kind, scope_id):
        chat = next((item for item in self.chats.list_chats()
                     if item.kind == kind and item.scope_id == scope_id), None)
        if chat is None or not self.chat_access.can_access(actor, chat.kind, chat.scope_id):
            raise NotFound("Chat not found")
        url = self.chats.join_url(d.sender, chat)
        if url:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or parsed.netloc != "t.me" or not parsed.path.startswith("/+"):
                raise ValueError("Invalid Telegram invitation")
            if not self.chat_access.can_access_sender(d.sender, chat.kind, chat.scope_id):
                raise Forbidden("Chat permission required")
        text = (f"Подайте заявку на вступление по ссылке.\n{url}" if url else
                "Чат доступен по вашим полномочиям. Ссылка появится после подключения выдачи приглашений.")
        return d.screen(f"{chat.title}\n\n{text}", [("К списку чатов", "chats"), HOME])

    def coordinator_action(self, d, action, args):
        self.require_coordinator(d)
        offset = args[0] if args else 0
        if action == "appeals":
            return self.page(d, "Обращения участников", self.bot.store.requests(d.db, offset, PAGE + 1),
                             offset, action, empty="Открытых обращений нет.",
                             entry=lambda row: (row["body"], "appeal_card", row["id"]))
        if action == "appeal_card":
            row = self.bot.store.request(d.db, args[0])
            if row is None:
                raise NotFound("Request not found")
            return d.screen(f"Обращение {row['id']}\nКод участника — {row['actor_id']}\n\n{row['body']}", [
                ("Отметить рассмотренным", "appeal_close", row["id"]), ("К обращениям", "appeals"), HOME,
            ])
        if action == "appeal_close":
            self.bot.store.close_request(d.db, args[0])
            return d.home("Обращение отмечено рассмотренным.")
        if action == "admissions":
            rows = self.bot.gateway.pending_registrations(d.sender, offset=offset, limit=PAGE + 1)
            return self.page(d, "Анкеты на рассмотрении", rows, offset, action,
                             empty="Анкет на рассмотрении нет.",
                             entry=lambda row: (row["display_name"], "admission_card", row["id"]))
        if action == "admission_card":
            target, = args
            profile = self.bot.gateway.registration_review_details(d.sender, target_id=target)
            territories, _ = self.bot.gateway.registration_catalogs()
            context = {"id": target}
            return d.screen(f"{profile.display_name}\nВозраст — {profile.age}\n"
                            f"Территория — {territories.get(profile.territory_id, profile.territory_id)}\n"
                            f"Код участника — {target}", [
                ("Подтвердить допуск", "new_form", "admit", context),
                ("Отклонить регистрацию", "new_form", "admission_reject", context),
                ("К анкетам", "admissions"), HOME,
            ])
        if action == "parent_reviews":
            rows = self.bot.gateway.pending_parental_reviews(d.sender, offset=offset, limit=PAGE + 1)
            return self.page(d, "Согласия родителей", rows, offset, action,
                             empty="Нет отправленных форм на проверку.",
                             entry=lambda row: (row["display_name"], "parent_review_card", row["id"]))
        consent_id, = args
        row = self.bot.gateway.get_parental_review_details(d.sender, consent_id=consent_id)
        return d.screen(f"Согласие родителя · версия {row['version']}\n"
                        f"Код ребёнка — {row['user_id']}\n"
                        f"Родство — {RELATIONS[row['relationship']]}\n"
                        f"Telegram ID родителя — {row['parent_sender']}\n\n"
                        "Проверьте личность и полномочия родителя по регламенту организации.", [
            ("Подтвердить после проверки", "new_form", "parent_review_accept", {"id": consent_id}),
            ("Отклонить согласие", "new_form", "parent_review_reject", {"id": consent_id}),
            ("К списку согласий", "parent_reviews"), HOME,
        ])

    def action(self, d, action, args):
        actor = self.bot.gateway.resolve_actor(d.sender)
        offset = args[0] if args else 0
        if action in {"events", "proposals"}:
            if action == "proposals":
                rows = self.events.review_queue(actor, offset=offset, limit=PAGE + 1)
                title, empty = "Предложения на рассмотрении", "Новых предложений нет."
            else:
                rows = self.events.list_mine(actor, offset=offset, limit=PAGE + 1)
                title, empty = "Мои мероприятия", "У вас пока нет мероприятий. Предложите своё или подайте заявку."
            return self.page(d, title, rows, offset, action, empty=empty,
                             entry=lambda row: (row["title"], "event", row["id"]))
        if action == "tasks":
            rows = self.tasks.list_mine(actor, offset=offset, limit=PAGE + 1)
            return self.page(d, "Мои задания", rows, offset, action, empty="У вас пока нет заданий.",
                             entry=lambda row: (row["title"], "task", row["id"]))
        if action == "event_tasks":
            event_id = args[0]
            offset = args[1] if len(args) > 1 else 0
            rows = self.tasks.list_for_event(actor, event_id)
            return self.page(d, "Задания мероприятия", rows[offset:offset + PAGE + 1], offset,
                             action, args=(event_id,), empty="У мероприятия пока нет заданий.",
                             entry=lambda row: (row["title"], "task", row["id"]))
        if action == "event":
            return self.event_card(d, actor, *args)
        if action == "task":
            return self.task_card(d, actor, *args)
        if action == "members":
            return self.members_page(d, actor, *args)
        if action == "member":
            return self.member_card(d, actor, *args)
        if action == "candidates":
            event_id, = args
            rows = self.members.find_candidates(actor, event_id)
            if not rows:
                return d.screen("По территории и направлению подходящих помощников пока нет.",
                                [("К мероприятию", "event", event_id)])
            event = self.managed_event(d, actor, event_id)
            options = [(f"Пригласить: {row['display_name']}", "selected_invite", event_id,
                        event["version"], row["user_id"]) for row in rows]
            return d.screen("Выберите помощника из подходящих участников.", [
                *options, ("К мероприятию", "event", event_id),
            ])
        if action == "selected_invite":
            event_id, version, user_id = args
            return d.begin("invite", {"id": event_id, "version": version}, values={"user_id": user_id})
        if action == "chats":
            return self.status_chat_list(d, actor, *args)
        if action == "chat":
            return self.open_chat(d, actor, *args)
        if action == "new_form":
            return d.begin(*args)
        return self.coordinator_action(d, action, args)

    def check_form(self, d, form):
        actor = self.bot.gateway.resolve_actor(d.sender)
        name, context = form["name"], form["context"]
        target = context.get("id")
        if name in {"approve", "reject"} | REVIEW_FORMS:
            self.require_coordinator(d)
        elif name in TASK_COMMANDS:
            if self.tasks.get(actor, target)["assignee_id"] != actor:
                raise Forbidden("Current executor required")
        elif name in (EVENT_COMMANDS.keys() | MEMBER_COMMANDS.keys() | {"assign", "report"}) - {"join"}:
            self.managed_event(d, actor, target)
        return actor

    def review(self, d, name, target, values):
        if name in {"admit", "admission_reject"}:
            command = (self.bot.gateway.approve_registration if name == "admit"
                       else self.bot.gateway.reject_registration)
            command(d.sender, target_id=target, **values)
            return d.home("Решение по анкете сохранено.")
        if name == "parent_review_accept":
            values = {**values, "verification_method": "electronic_form"}
        self.bot.gateway.review_parental_consent(
            d.sender, consent_id=target, approved=name == "parent_review_accept", **values,
        )
        return d.home("Решение по согласию сохранено. Допуск по анкете подтверждается отдельно.")

    def submit(self, d, form):
        actor = self.check_form(d, form)
        name, context, values = form["name"], form["context"], form["values"]
        request_id = form["request_id"]
        target = context.get("id")
        if name == "propose":
            self.events.propose(actor, request_id, **values)
            return d.home("Предложение отправлено и ожидает решения координатора.")
        if name == "appeal":
            self.bot.store.receive_request(d.db, request_id, actor, values["body"])
            return d.home(f"Обращение принято и доступно координатору. Номер — {request_id}.")
        if name in REVIEW_FORMS:
            return self.review(d, name, target, values)
        expected = context["version"]
        if name == "report":
            event = self.managed_event(d, actor, target)
            if event["version"] != expected or event["status"] != "ongoing":
                raise Conflict("Event changed or is no longer ongoing")
            self.bot.store.save_report(d.db, request_id, target, actor, **values)
            return d.home("Отчёт сохранён. Завершить мероприятие можно из его карточки.")
        kwargs = {**context.get("command", {}), **values, "expected_version": expected}
        if name in EVENT_COMMANDS:
            getattr(self.events, EVENT_COMMANDS[name])(actor, request_id, target, **kwargs)
            d.state.pop("form")
            return self.event_card(d, actor, target, "Решение по мероприятию сохранено.")
        if name in MEMBER_COMMANDS:
            getattr(self.members, MEMBER_COMMANDS[name])(actor, request_id, target, **kwargs)
            if name == "join":
                member = self.members.my_participation(actor, target)
                notice = ("Приглашение принято. Вы участник мероприятия." if member["status"] == "active"
                          else "Заявка принята и ожидает решения ответственного.")
                return d.home(notice)
            return d.home("Приглашение сохранено." if name == "invite" else "Решение по заявке сохранено.")
        if name == "assign":
            kwargs["assignee_id"] = kwargs.pop("user_id")
            self.tasks.assign(actor, request_id, target, **kwargs)
            return d.home("Задание назначено.")
        self.tasks.set_status(actor, request_id, target, **kwargs)
        d.state.pop("form")
        notice = ("Запрос помощи сохранён для ответственного." if name == "task_help"
                  else "Статус задания сохранён.")
        return self.task_card(d, actor, target, notice)

    def refresh_form(self, d, form):
        actor = self.check_form(d, form)
        name, context = form["name"], form["context"]
        target, previous = context.get("id"), context.get("version")
        if previous is None:
            return None
        if name == "join":
            version = self.members.join_version(actor, target)
            summary = "Мероприятие изменилось. Подтвердить заявку ещё раз?"
        elif name in TASK_COMMANDS:
            row = self.tasks.get(actor, target)
            version = row["version"]
            summary = f"{row['title']} · текущий статус: {TASK_LABELS[row['status']]}."
        else:
            row = self.events.get(actor, target)
            version = row["version"]
            summary = f"{row['title']} · текущий статус: {EVENT_LABELS[row['status']]}."
        if version == previous:
            return None
        context.update(version=version, summary=summary)
        return "Данные изменились после открытия карточки. Проверьте форму и подтвердите решение повторно."


COORDINATOR_ACTIONS = {
    "appeals", "appeal_card", "appeal_close", "admissions", "admission_card",
    "parent_reviews", "parent_review_card",
}
