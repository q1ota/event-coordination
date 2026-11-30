"""Registration, versioned consent, profile and parental consent screens."""
from datetime import date, datetime
from urllib.parse import quote

from .forms import FormInputError, HELP_OPTIONS, format_date
from ..identity.models import RegistrationStatus

CONSENTS = {"rules": "Правила участия", "personal_data": "Обработка персональных данных"}
RELATIONS = {"mother": "Мать", "father": "Отец", "legal_guardian": "Законный опекун"}
PARENT_STEPS = (
    "Подтверждаю, что являюсь законным представителем.",
    "Даю согласие на участие ребёнка.",
    "Принимаю условия обработки данных.",
)
STATUS = {
    "draft": "Анкета ещё не отправлена.", "pending": "Анкета ожидает решения координатора.",
    "active": "Анкета одобрена.", "rejected": "Регистрация отклонена. Свяжитесь с координатором.",
    "revoked": "Допуск отозван. Свяжитесь с координатором.",
}


class Enrollment:
    def __init__(self, gateway, ages, texts, *, username=""):
        self.gateway = gateway
        self.ages = ages
        self.texts = texts
        self.username = username

    def home(self, d, notice=""):
        try:
            profile = self.gateway.get_my_profile(d.sender)
        except PermissionError:
            message = "Помощник по организации мероприятий. Заполните анкету, чтобы получить доступ."
            return d.screen(self.with_notice(notice, message), [("Начать регистрацию", "register")])
        options = [("Мой профиль", "profile")]
        try:
            self.gateway.resolve_actor(d.sender)
        except PermissionError:
            message = STATUS[profile.status]
            if profile.status == RegistrationStatus.ACTIVE:
                message += " Рабочий доступ приостановлен."
            if profile.status == RegistrationStatus.DRAFT:
                options.insert(0, ("Продолжить регистрацию", "register"))
            if profile.status in {RegistrationStatus.PENDING, RegistrationStatus.ACTIVE}:
                if self.gateway.missing_my_consents(d.sender):
                    options.insert(0, ("Обновить согласия", "consents"))
                if profile.age is not None:
                    if not self.ages.allows_admission(profile.age):
                        message += " Рабочий допуск для вашего возраста пока закрыт."
                    elif self.ages.requires_parental_consent(profile.age):
                        message += " Для допуска требуется проверенное согласие родителя."
                        message += " Если форма уже отправлена, дождитесь проверки."
                        if self.username and "parental" in self.texts:
                            options.append(("Ссылка для родителя", "parent_link"))
            return d.screen(self.with_notice(notice, message), options)
        return d.bot.work.menu(d, notice)

    @staticmethod
    def with_notice(notice, message):
        return f"{notice}\n\n{message}" if notice else message

    def start(self, d):
        profile = self.gateway.start_registration(d.sender)
        if profile.status != RegistrationStatus.DRAFT:
            return d.home()
        if profile.display_name and profile.birth_date:
            return self.consent_screen(d, allow_edit=True)
        return d.begin("registration", {"id": profile.user_id})

    def edit(self, d):
        profile = self.gateway.get_my_profile(d.sender)
        return d.begin("registration", {"id": profile.user_id}, values={
            "display_name": profile.display_name, "territory_id": profile.territory_id,
            "birth_date": profile.birth_date, "interests": list(profile.interests),
            "help_types": list(profile.help_types),
        }, review=True)

    def save_profile(self, d, values):
        self.gateway.update_my_profile(d.sender, **{
            **values, "birth_date": date.fromisoformat(values["birth_date"]),
        })
        d.state.pop("form", None)
        return self.consent_screen(d, allow_edit=True)

    def profile(self, d):
        profile = self.gateway.get_my_profile(d.sender)
        territories, directions = self.gateway.registration_catalogs()
        interests = ", ".join(directions.get(item, item) for item in profile.interests)
        help_types = ", ".join(HELP_OPTIONS.get(item, item) for item in profile.help_types)
        birth_date = format_date(profile.birth_date) if profile.birth_date else "не указана"
        details = (
            f"{profile.display_name or 'Имя не заполнено'}\n{STATUS[profile.status]}\n"
            f"Территория — {territories.get(profile.territory_id, 'не указана')}\n"
            f"Дата рождения — {birth_date}\n"
            f"Интересы — {interests or 'не указаны'}\n"
            f"Чем могу помочь — {help_types or 'не указано'}\n"
            f"Ваш код участника — {profile.user_id}\n"
            f"Ваш Telegram ID — {d.sender}"
        )
        options = []
        if profile.status == RegistrationStatus.DRAFT and profile.birth_date:
            options.append(("Исправить анкету", "edit_registration"))
        for kind, label in CONSENTS.items():
            options.append((f"Отозвать согласие: {label.lower()}", "withdraw", kind))
        options.append(("В меню", "home"))
        return d.screen(details, options)

    def consent_screen(self, d, *, allow_edit=False):
        missing = self.gateway.missing_my_consents(d.sender)
        options = []
        if allow_edit:
            options.append(("Исправить анкету", "edit_registration"))
        options.append(("В меню", "home"))
        if missing:
            kind = missing[0]
            document = self.texts[kind]
            options.insert(0, ("Принимаю", "accept_consent", kind, document.version))
            return d.screen(f"{CONSENTS[kind]} · версия {document.version}\n\n{document.text}", options)
        profile = self.gateway.get_my_profile(d.sender)
        if profile.status == RegistrationStatus.DRAFT:
            options.insert(0, ("Отправить анкету", "send_registration"))
            return d.screen("Обязательные согласия приняты. Отправьте анкету координатору.", options)
        return d.home("Согласия актуальны.")

    def parent_open(self, d, token):
        if not self.ages.minors_enabled or "parental" not in self.texts:
            raise FormInputError("Электронное родительское согласие пока недоступно.")
        form = self.gateway.open_parental_form(d.sender, token=token)
        if self.texts["parental"].version != form["version"]:
            raise FormInputError("Запросите у ребёнка актуальную ссылку.")
        d.state.clear()
        expiry = int(datetime.fromisoformat(form["expires_at"]).timestamp())
        d.state["parent"] = {"token": token, "version": form["version"], "step": 0, "expires": expiry}
        return self.parent_screen(d)

    def parent_screen(self, d):
        parent = d.state["parent"]
        if not self.ages.minors_enabled or self.texts["parental"].version != parent["version"]:
            raise FormInputError("Согласие обновилось. Запросите у ребёнка новую ссылку.")
        self.gateway.open_parental_form(d.sender, token=parent["token"])
        step = parent["step"]
        if step == 0:
            document = self.texts["parental"]
            message = f"Согласие родителя · версия {document.version}\n\n{document.text}\n\nУкажите, кем вы приходитесь ребёнку."
            options = [(label, "parent_relation", relation) for relation, label in RELATIONS.items()]
        elif step <= len(PARENT_STEPS):
            message = PARENT_STEPS[step - 1]
            options = [("Подтверждаю", "parent_check", step)]
        else:
            message = "Отправить согласие координатору на проверку?"
            options = [("Отправить согласие", "parent_send")]
        if step:
            options.append(("Назад", "parent_back"))
        options.append(("Отменить", "cancel"))
        return d.screen(message, options)

    def action(self, d, action, args):
        if action == "register":
            return self.start(d)
        if action == "edit_registration":
            return self.edit(d)
        if action == "profile":
            return self.profile(d)
        if action == "consents":
            return self.consent_screen(d)
        if action == "accept_consent":
            kind, version = args
            if self.texts[kind].version != version:
                return self.consent_screen(d, allow_edit=True)
            self.gateway.accept_my_consent(d.sender, consent_type=kind, version=version)
            return self.consent_screen(
                d, allow_edit=self.gateway.get_my_profile(d.sender).status == RegistrationStatus.DRAFT
            )
        if action == "withdraw":
            kind, = args
            return d.screen(f"Отозвать согласие «{CONSENTS[kind]}»? Рабочий доступ будет приостановлен.",
                            [("Отозвать", "confirm_withdraw", kind), ("Назад", "profile")])
        if action == "confirm_withdraw":
            self.gateway.withdraw_my_consent(d.sender, consent_type=args[0])
            return d.home("Согласие отозвано.")
        if action == "send_registration":
            self.gateway.submit_my_registration(d.sender)
            return d.home("Анкета отправлена координатору.")
        if action == "parent_link":
            if not self.username or "parental" not in self.texts:
                raise FormInputError("Электронное согласие пока недоступно.")
            token = self.gateway.issue_parental_invitation(d.sender)
            url = f"https://t.me/{self.username}?start={quote(token, safe='')}"
            return d.screen(f"Перешлите эту ссылку родителю лично. Ссылка действует 24 часа.\n{url}",
                            [("В меню", "home")])
        parent = d.state["parent"]
        if action == "parent_relation":
            parent["relationship"] = args[0]
            parent["step"] = 1
        elif action == "parent_check":
            step, = args
            parent.setdefault("checks", {})[str(step)] = True
            parent["step"] += 1
        elif action == "parent_back":
            parent["step"] -= 1
            checks = parent.setdefault("checks", {})
            for step in tuple(checks):
                if int(step) >= parent["step"]:
                    checks.pop(step)
        elif action == "parent_send":
            checks = parent["checks"]
            self.gateway.submit_parental_form(
                d.sender, token=parent["token"], version=parent["version"],
                relationship=parent["relationship"], confirms_guardianship=checks.get("1") is True,
                accepts_participation=checks.get("2") is True, accepts_data_terms=checks.get("3") is True,
            )
            return d.home("Согласие отправлено на проверку координатору.")
        return self.parent_screen(d)


ACTIONS = {
    "register", "edit_registration", "profile", "consents", "accept_consent",
    "withdraw", "confirm_withdraw", "send_registration", "parent_link",
    "parent_relation", "parent_check", "parent_back", "parent_send",
}
