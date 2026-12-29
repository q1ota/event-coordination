from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call
from uuid import uuid4

from event_coordination.bot.__main__ import load_config, setup
from event_coordination.bot.model import Button, Chat, Incoming, Reply
from event_coordination.bot.telegram import TelegramClient, TelegramError, message_parts, private_update
from event_coordination.contracts import CompletionEvidence
from event_coordination.identity.admission import AdmissionPolicy
from event_coordination.identity.bootstrap import BootstrapService
from event_coordination.identity.chat_access import ChatKind
from event_coordination.identity.repository import IdentityRepository


class LiveChatStub:
    def __init__(self):
        self.chats = [
            Chat(ChatKind.COORDINATION, "", "Координация"),
            Chat(ChatKind.EVENT, str(uuid4()), "Закрытый чат чужого события"),
        ]
        self.invited = []

    def list_chats(self):
        return self.chats

    def join_url(self, sender, chat):
        self.invited.append((sender, chat.kind))
        return "https://t.me/+synthetic"


class BotTest(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

        config_path = Path(__file__).resolve().parents[1] / "examples" / "u3_config.json"

        self.config = load_config(config_path)
        self.config["ages"]["minors_enabled"] = True

        self.chats = LiveChatStub()
        self.delivery = None

        self.reopen()

        actor = self.seed_profile(1, "Координатор")

        policy = AdmissionPolicy(18, "demo-1", "demo-1", "demo-1")

        repository = IdentityRepository(
            self.folder / "identity.sqlite",
            age_policy=self.bot.ages
        )

        BootstrapService(repository, policy=policy).initialize(
            1,
            operator_ref="test",
            reason="Synthetic"
        )

        self.assertEqual(self.bot.gateway.resolve_actor(1), actor)

    def reopen(self):
        self.bot = setup(
            self.config,
            self.folder,
            username="SyntheticBot",
            chats=self.chats,
            delivery=self.delivery
        )

    def seed_profile(self, sender, name, birth_date=date(1990, 1, 1)):
        gateway = self.bot.gateway
        profile = gateway.start_registration(sender)

        gateway.update_my_profile(
            sender,
            display_name=name,
            birth_date=birth_date,
            territory_id="kazan",
            interests=("education",),
            help_types=("организация",)
        )

        for kind in ("rules", "personal_data"):
            gateway.accept_my_consent(
                sender,
                consent_type=kind,
                version="demo-1"
            )

        gateway.submit_my_registration(sender)

        return profile.user_id

    def participant(self, sender, name):
        user_id = self.seed_profile(sender, name)

        self.bot.gateway.approve_registration(
            1,
            target_id=user_id,
            reason="Synthetic"
        )

        return user_id

    def send(self, sender, text="", *, callback="", photo="", key=None):
        return self.bot.handle(
            Incoming(
                sender,
                key or str(uuid4()),
                text,
                callback,
                photo
            )
        )

    @staticmethod
    def button(reply, label):
        return next(
            button.callback
            for button in reply.buttons
            if button.label == label
        )

    def click(self, sender, reply, label):
        return self.send(
            sender,
            callback=self.button(reply, label)
        )

    def enter(self, sender, *fields):
        for value in fields:
            reply = self.send(sender, value)

        return reply

    def propose(self, sender, title):
        response = self.send(sender, "/start")

        self.click(
            sender,
            response,
            "Предложить мероприятие"
        )

        confirmation = self.enter(
            sender,
            title,
            "Школа",
            "10.06.2028 15:00 +03:00",
            "Казань",
            "Образование",
            "Обучение",
            "Нужны ведущие"
        )

        return confirmation

    def card(self, sender, title, listing="Мои мероприятия"):
        page = self.click(
            sender,
            self.send(sender, "/start"),
            listing
        )

        return self.click(sender, page, title)

    def approve(self, title, owner_id):
        card = self.card(
            1,
            title,
            "Предложения на рассмотрении"
        )

        self.click(1, card, "Утвердить предложение")

        form = self.send(1, owner_id)

        self.click(1, form, "Подтвердить")

        actor = self.bot.gateway.resolve_actor(1)

        with self.bot.work.events.store.transaction() as db:
            return actor, db.execute(
                "SELECT id FROM events WHERE title=?",
                (title,)
            ).fetchone()["id"]

    def test_menu_empty_states_and_form_cancellation(self):
        actor = self.participant(2, "Участник")

        expected = [
            "Мои мероприятия",
            "Мои задания",
            "Доступные чаты",
            "Вступить в мероприятие",
            "Предложить мероприятие",
            "Обратиться к координатору",
            "Мой профиль"
        ]

        self.assertEqual(
            [button.label for button in self.send(2, "/start").buttons],
            expected
        )

        for label, message in [
            ("Мои мероприятия", "пока нет мероприятий"),
            ("Мои задания", "пока нет заданий"),
            ("Доступные чаты", "Нет привязанных чатов")
        ]:
            screen = self.click(
                2,
                self.send(2, "/start"),
                label
            )

            self.assertIn(message, screen.text)

        confirmation = self.propose(
            2,
            "Отменённый черновик"
        )

        self.assertIn(
            "Действие отменено",
            self.click(2, confirmation, "Отменить").text
        )

        self.assertIn(
            "кнопка устарела",
            self.click(2, confirmation, "Подтвердить").text
        )

        self.assertEqual(
            self.bot.work.events.list_mine(actor),
            []
        )

    def test_registration_resume_validate_edit_and_review(self):
        start = self.send(2, "/start")

        self.click(2, start, "Начать регистрацию")
        self.send(2, "Участник")

        self.reopen()

        self.assertIn(
            "Введите название населённого пункта.",
            self.send(2, "/start").text
        )

        self.send(2, "Казань")

        self.assertIn(
            "день, месяц, год",
            self.send(2, "2006-14-08").text
        )

        interests = self.send(2, "14.08.1990")

        self.assertNotIn(
            "Далее",
            [button.label for button in interests.buttons]
        )

        interests = self.click(2, interests, "Культура")

        self.assertTrue(interests.replace)

        self.assertIn(
            "✓ Культура",
            [button.label for button in interests.buttons]
        )

        interests = self.click(
            2,
            interests,
            "Образование"
        )

        help_step = self.click(
            2,
            interests,
            "Далее"
        )

        self.assertIn(
            "Чем вы готовы помочь",
            help_step.text
        )

        help_step = self.click(
            2,
            help_step,
            "Организация"
        )

        confirmation = self.click(
            2,
            help_step,
            "Далее"
        )

        self.assertIn(
            "Республика Татарстан, Казань",
            confirmation.text
        )

        self.assertIn(
            "14.08.1990",
            confirmation.text
        )

        self.assertIn(
            "Интересы — Культура, Образование",
            confirmation.text
        )

        self.assertNotIn("kazan", confirmation.text)

        edit = self.click(
            2,
            confirmation,
            "Изменить варианты помощи"
        )

        edit = self.send(
            2,
            "Могу встречать участников"
        )

        confirmation = self.click(
            2,
            edit,
            "Далее"
        )

        self.assertIn(
            "Чем могу помочь — Могу встречать участников",
            confirmation.text
        )

        rules = self.click(
            2,
            confirmation,
            "Подтвердить"
        )

        data = self.click(
            2,
            rules,
            "Принимаю"
        )

        self.assertIn(
            "Обработка персональных данных",
            data.text
        )

        submit = self.click(
            2,
            data,
            "Принимаю"
        )

        pending = self.click(
            2,
            submit,
            "Отправить анкету"
        )

        self.assertIn(
            "ожидает решения",
            pending.text
        )

        self.assertNotIn(
            "Мои задания",
            [button.label for button in pending.buttons]
        )

        before = self.bot.gateway.get_my_profile(2)

        self.send(2, "/start")

        self.assertEqual(
            before.user_id,
            self.bot.gateway.get_my_profile(2).user_id
        )

        queue = self.click(
            1,
            self.send(1, "/start"),
            "Анкеты на рассмотрении"
        )

        card = self.click(
            1,
            queue,
            "Участник"
        )

        self.click(
            1,
            card,
            "Подтвердить допуск"
        )

        confirmed = self.click(
            1,
            self.send(1, "Проверено"),
            "Подтвердить"
        )

        self.assertIn(
            "Решение по анкете сохранено",
            confirmed.text
        )

        profile = self.bot.gateway.get_my_profile(2)

        self.assertEqual(
            profile.help_types,
            ("Могу встречать участников",)
        )

        self.assertEqual(
            profile.birth_date,
            "1990-08-14"
        )

        self.assertEqual(
            set(profile.interests),
            {"culture", "education"}
        )

        menu = self.send(2, "/start")

        self.assertEqual(
            len(menu.buttons),
            7
        )

        profile_page = self.click(
            2,
            menu,
            "Мой профиль"
        )

        withdraw = self.click(
            2,
            profile_page,
            "Отозвать согласие: правила участия"
        )

        self.assertIn(
            "Согласие отозвано",
            self.click(2, withdraw, "Отозвать").text
        )

        consent = self.click(
            2,
            self.send(2, "/start"),
            "Обновить согласия"
        )

        pending = self.click(
            2,
            consent,
            "Принимаю"
        )

        self.assertIn(
            "ожидает решения",
            pending.text
        )

    def test_registration_accepts_russian_text_and_edits_existing_draft(self):
        self.click(
            2,
            self.send(2, "/start"),
            "Начать регистрацию"
        )

        self.enter(
            2,
            "Участник",
            "  казань  ",
            "14-08-1990"
        )

        interests = self.send(
            2,
            "культура, ОБРАЗОВАНИЕ"
        )

        help_step = self.click(
            2,
            interests,
            "Далее"
        )

        help_step = self.send(
            2,
            "ФОТО И ВИДЕО, привезти материалы"
        )

        confirmation = self.click(
            2,
            help_step,
            "Далее"
        )

        self.reopen()

        confirmation = self.send(2, "/start")

        self.assertIn(
            "Фото и видео, привезти материалы",
            confirmation.text
        )

        edit = self.click(
            2,
            confirmation,
            "Изменить интересы"
        )

        edit = self.click(
            2,
            edit,
            "✓ Культура"
        )

        confirmation = self.click(
            2,
            edit,
            "Назад"
        )

        self.assertIn(
            "Интересы — Культура, Образование",
            confirmation.text
        )

        consent = self.click(
            2,
            confirmation,
            "Подтвердить"
        )

        confirmation = self.click(
            2,
            consent,
            "Исправить анкету"
        )

        name = self.click(
            2,
            confirmation,
            "Изменить имя"
        )

        confirmation = self.send(
            2,
            "Новое имя"
        )

        self.assertIn(
            "Имя — Новое имя",
            confirmation.text
        )

        self.assertIn(
            "Дата рождения — 14.08.1990",
            confirmation.text
        )

    def test_parental_review_before_minor_admission(self):
        today = date.today()

        child = self.seed_profile(
            2,
            "Ребёнок",
            date(today.year - 14, 1, 1)
        )

        link = self.click(
            2,
            self.send(2, "/start"),
            "Ссылка для родителя"
        )

        token = link.text.split("?start=")[-1]

        self.assertIn(
            "Действие недоступно",
            self.send(2, "/start " + token).text
        )

        form = self.send(3, "/start " + token)

        self.assertIn(
            "Тестовая форма",
            form.text
        )

        step = self.click(
            3,
            form,
            "Мать"
        )

        for _ in range(3):
            step = self.click(
                3,
                step,
                "Подтверждаю"
            )

        self.assertIn(
            "отправлено на проверку",
            self.click(3, step, "Отправить согласие").text
        )

        queue = self.click(
            1,
            self.send(1, "/start"),
            "Согласия родителей"
        )

        details = self.click(
            1,
            queue,
            "Ребёнок"
        )

        self.assertIn(
            "Telegram ID родителя — 3",
            details.text
        )

        self.click(
            1,
            details,
            "Подтвердить после проверки"
        )

        confirm = self.enter(
            1,
            "TEST-123",
            "Проверка на стенде"
        )

        self.assertIn(
            "Допуск по анкете подтверждается отдельно",
            self.click(1, confirm, "Подтвердить").text
        )

        self.assertIn(
            "ожидает решения",
            self.send(2, "/start").text
        )

        self.bot.gateway.approve_registration(
            1,
            target_id=child,
            reason="Synthetic"
        )

        self.assertIn(
            "Выберите действие",
            self.send(2, "/start").text
        )

    def test_proposal_participation_tasks_and_report(self):
        owner = self.participant(2, "Ответственный")
        worker = self.participant(3, "Исполнитель")

        declined = self.propose(
            2,
            "Отклоняемое событие"
        )

        self.click(
            2,
            declined,
            "Подтвердить"
        )

        card = self.card(
            1,
            "Отклоняемое событие",
            "Предложения на рассмотрении"
        )

        self.click(
            1,
            card,
            "Отклонить предложение"
        )

        rejected = self.click(
            1,
            self.send(1, "Нет помещения"),
            "Подтвердить"
        )

        self.assertIn(
            "Нет помещения",
            rejected.text
        )

        form = self.propose(2, "Семинар")
        callback = self.button(form, "Подтвердить")

        result = self.send(
            2,
            callback=callback,
            key="submit-proposal"
        )

        self.assertIn(
            "ожидает решения",
            result.text
        )

        self.assertIn(
            "уже обработано",
            self.send(
                2,
                callback=callback,
                key="submit-proposal"
            ).text
        )

        self.assertIn(
            "кнопка устарела",
            self.send(2, callback=callback).text
        )

        self.assertEqual(
            len(self.bot.work.events.list_mine(owner)),
            2
        )

        _, event_id = self.approve(
            "Семинар",
            owner
        )

        menu = self.send(3, "/start")

        self.click(
            3,
            menu,
            "Вступить в мероприятие"
        )

        join = self.send(3, event_id)

        self.assertIn(
            "Заявка принята",
            self.click(3, join, "Подтвердить").text
        )

        card = self.card(2, "Семинар")

        members = self.click(
            2,
            card,
            "Участники и заявки"
        )

        member = self.click(
            2,
            members,
            "Рассмотреть: Исполнитель"
        )

        accept = self.click(
            2,
            member,
            "Принять участника"
        )

        self.click(2, accept, "Подтвердить")

        card = self.card(2, "Семинар")

        self.click(
            2,
            card,
            "Назначить задание"
        )

        assignment = self.enter(
            2,
            "Подготовить слайды",
            worker,
            "2028-06-01T14:00:00+03:00"
        )

        self.assertIn(
            "Задание назначено",
            self.click(2, assignment, "Подтвердить").text
        )

        task = self.card(
            3,
            "Подготовить слайды",
            "Мои задания"
        )

        progress = self.click(
            3,
            task,
            "Выполняется"
        )

        task = self.click(
            3,
            progress,
            "Подтвердить"
        )

        self.click(
            3,
            task,
            "Нужна помощь"
        )

        help_form = self.send(
            3,
            "Нужны материалы"
        )

        task = self.click(
            3,
            help_form,
            "Подтвердить"
        )

        self.assertIn(
            "Запрос помощи сохранён для ответственного",
            task.text
        )

        outbox = self.bot.work.events.store.pending_messages()

        self.assertTrue(
            any(
                msg["topic"] == "task.help_requested"
                for msg in outbox
            )
        )

        done = self.click(
            3,
            task,
            "Выполнено"
        )

        self.assertIn(
            "Выполнено",
            self.click(3, done, "Подтвердить").text
        )

        card = self.card(2, "Семинар")

        prepare = self.click(
            2,
            card,
            "Начать подготовку"
        )

        card = self.click(
            2,
            prepare,
            "Подтвердить"
        )

        run = self.click(
            2,
            card,
            "Начать мероприятие"
        )

        card = self.click(
            2,
            run,
            "Подтвердить"
        )

        self.click(
            2,
            card,
            "Заполнить итоговый отчёт"
        )

        self.send(
            2,
            "Подготовили слайды и провели семинар"
        )

        self.send(
            2,
            photo="telegram-file-id"
        )

        self.reopen()

        photos = self.send(2, "/start")

        self.assertIn(
            "Прикреплено фото: 1",
            photos.text
        )

        report = self.click(
            2,
            photos,
            "Далее"
        )

        self.assertIn(
            "Отчёт сохранён",
            self.click(2, report, "Подтвердить").text
        )

        self.assertEqual(
            self.bot.store.read_report(event_id)["photos"],
            ["telegram-file-id"]
        )

        card = self.card(2, "Семинар")

        finish = self.click(
            2,
            card,
            "Завершить мероприятие"
        )

        completed = self.click(
            2,
            finish,
            "Подтвердить"
        )

        self.assertIn(
            "Ожидаются доставка итогов и архивирование чата",
            completed.text
        )

        report_id = self.bot.store.read_report(event_id)["id"]

        self.delivery = Mock()

        self.delivery.get.return_value = CompletionEvidence(
            report_id,
            True,
            True
        )

        self.reopen()

        card = self.card(2, "Семинар")

        archive = self.click(
            2,
            card,
            "Подтвердить архивирование"
        )

        self.assertIn(
            "В архиве",
            self.click(2, archive, "Подтвердить").text
        )

    def test_invitation_access_and_inbox(self):
        owner = self.participant(2, "Ответственный")

        self.participant(3, "Помощник")

        self.click(
            2,
            self.propose(2, "Встреча"),
            "Подтвердить"
        )

        _, event_id = self.approve(
            "Встреча",
            owner
        )

        self.chats.chats.append(
            Chat(
                ChatKind.EVENT,
                event_id,
                "Чат встречи"
            )
        )

        card = self.card(2, "Встреча")

        candidates = self.click(
            2,
            card,
            "Подобрать помощников"
        )

        field = self.click(
            2,
            candidates,
            "Пригласить: Помощник"
        )

        form = self.click(
            2,
            field,
            "Оставить ответ"
        )

        self.assertIn(
            "Приглашение сохранено",
            self.click(2, form, "Подтвердить").text
        )

        menu = self.send(3, "/start")

        before = self.click(
            3,
            menu,
            "Доступные чаты"
        )

        self.assertIn(
            "Нет привязанных чатов",
            before.text
        )

        card = self.card(3, "Встреча")

        accepted = self.click(
            3,
            card,
            "Принять приглашение"
        )

        self.click(
            3,
            accepted,
            "Подтвердить"
        )

        menu = self.send(3, "/start")

        chats = self.click(
            3,
            menu,
            "Доступные чаты"
        )

        self.assertNotIn(
            "Закрытый чат чужого события",
            [button.label for button in chats.buttons]
        )

        chat = self.click(
            3,
            chats,
            "Чат встречи"
        )

        self.assertIn(
            "https://t.me/+synthetic",
            chat.text
        )

        self.assertEqual(
            self.chats.invited,
            [(3, ChatKind.EVENT)]
        )

        menu = self.send(3, "/start")

        self.click(
            3,
            menu,
            "Обратиться к координатору"
        )

        form = self.send(
            3,
            "Нужна информация"
        )

        self.assertIn(
            "Обращение принято",
            self.click(3, form, "Подтвердить").text
        )

        queue = self.click(
            1,
            self.send(1, "/start"),
            "Обращения участников"
        )

        card = self.click(
            1,
            queue,
            "Нужна информация"
        )

        self.assertIn(
            "Нужна информация",
            card.text
        )

        self.assertIn(
            "отмечено рассмотренным",
            self.click(1, card, "Отметить рассмотренным").text
        )

        chat_list = self.click(
            3,
            self.send(3, "/start"),
            "Доступные чаты"
        )

        self.bot.gateway.withdraw_my_consent(
            3,
            consent_type="rules"
        )

        self.assertIn(
            "Действие недоступно",
            self.click(3, chat_list, "Чат встречи").text
        )

        self.assertEqual(
            self.chats.invited,
            [(3, ChatKind.EVENT)]
        )

    def test_report_without_photos_keeps_text_after_conflict(self):
        owner = self.participant(
            2,
            "Ответственный"
        )

        self.click(
            2,
            self.propose(2, "Отчёт"),
            "Подтвердить"
        )

        _, event_id = self.approve(
            "Отчёт",
            owner
        )

        for label in (
            "Начать подготовку",
            "Начать мероприятие"
        ):
            form = self.click(
                2,
                self.card(2, "Отчёт"),
                label
            )

            self.click(
                2,
                form,
                "Подтвердить"
            )

        self.click(
            2,
            self.card(2, "Отчёт"),
            "Заполнить итоговый отчёт"
        )

        body = "Провели встречу и согласовали план"

        photos = self.send(2, body)

        confirmation = self.click(
            2,
            photos,
            "Без фотографий"
        )

        event = self.bot.work.events.get(
            owner,
            event_id
        )

        self.bot.work.events.escalate_problem(
            owner,
            "external-event-change",
            event_id,
            description="Изменилась площадка",
            expected_version=event["version"],
        )

        confirmation = self.click(
            2,
            confirmation,
            "Подтвердить"
        )

        self.assertIn(
            "Данные изменились",
            confirmation.text
        )

        self.assertIn(
            body,
            confirmation.text
        )

        self.assertIsNone(
            self.bot.store.read_report(event_id)
        )

        self.assertIn(
            "Отчёт сохранён",
            self.click(2, confirmation, "Подтвердить").text
        )

        report = self.bot.store.read_report(event_id)

        self.assertEqual(
            (report["body"], report["photos"]),
            (body, [])
        )

    def test_concurrent_event_change_requires_explicit_reconfirmation(self):
        owner = self.participant(
            2,
            "Ответственный"
        )

        worker = self.participant(
            3,
            "Помощник"
        )

        self.click(
            2,
            self.propose(2, "Заявки"),
            "Подтвердить"
        )

        _, event_id = self.approve(
            "Заявки",
            owner
        )

        card = self.card(2, "Заявки")

        self.click(
            2,
            card,
            "Пригласить по коду участника"
        )

        old = self.send(2, worker)

        event = self.bot.work.events.get(
            owner,
            event_id
        )

        self.bot.work.events.advance(
            owner,
            "outside-advance",
            event_id,
            status="preparing",
            expected_version=event["version"]
        )

        stale = self.click(
            2,
            old,
            "Подтвердить"
        )

        self.assertIn(
            "Данные изменились",
            stale.text
        )

        self.assertIn(
            worker,
            stale.text
        )

        self.assertIn(
            "Приглашение сохранено",
            self.click(2, stale, "Подтвердить").text
        )

    def test_another_sender_and_revoked_sender_cannot_use_buttons(self):
        self.participant(
            2,
            "Участник"
        )

        self.participant(
            3,
            "Другой участник"
        )

        form = self.propose(
            2,
            "Событие"
        )

        button = self.button(
            form,
            "Подтвердить"
        )

        self.assertIn(
            "кнопка устарела",
            self.send(3, callback=button).text
        )

        self.bot.gateway.withdraw_my_consent(
            2,
            consent_type="rules"
        )

        self.assertIn(
            "Действие недоступно",
            self.send(2, callback=button).text
        )


class TelegramUpdateTest(TestCase):
    def test_callbacks_take_sender_from_query_and_require_private_chat(self):
        callback = {
            "update_id": 99,
            "callback_query": {
                "id": "query",
                "from": {
                    "id": 42,
                    "is_bot": False
                },
                "data": "token",
                "message": {
                    "message_id": 9,
                    "from": {
                        "id": 10,
                        "is_bot": True
                    },
                    "chat": {
                        "id": 42,
                        "type": "private"
                    },
                },
            }
        }

        incoming, query_id = private_update(
            callback,
            10
        )

        self.assertEqual(
            (
                incoming.sender,
                incoming.callback,
                query_id
            ),
            (42, "token", "query")
        )

        self.assertEqual(
            incoming.message_id,
            9
        )

        callback["callback_query"]["message"]["chat"]["type"] = (
            "supergroup"
        )

        self.assertIsNone(
            private_update(callback, 10)
        )

    def test_photo_message_and_text_chunks(self):
        update = {
            "update_id": 99,
            "message": {
                "message_id": 3,
                "from": {
                    "id": 42,
                    "is_bot": False
                },
                "chat": {
                    "id": 42,
                    "type": "private"
                },
                "photo": [
                    {"file_id": "small"},
                    {"file_id": "large"}
                ],
            }
        }

        incoming, _ = private_update(
            update,
            10
        )

        self.assertEqual(
            incoming.photo,
            "large"
        )

        parts = list(
            message_parts("😀" * 4001)
        )

        self.assertEqual(
            list(map(len, parts)),
            [2000, 2000, 1]
        )

    def test_multiselect_updates_message_and_falls_back_if_edit_is_unavailable(self):
        client = TelegramClient("123:synthetic")

        client.call = Mock()

        reply = Reply(
            "Выбрано",
            (
                Button("✓ Культура", "callback"),
            ),
            replace=True
        )

        client.send(
            42,
            reply,
            message_id=9
        )

        params = {
            "chat_id": 42,
            "text": "Выбрано",
            "link_preview_options": {
                "is_disabled": True
            },
            "reply_markup": {
                "inline_keyboard": [
                    [
                        {
                            "text": "✓ Культура",
                            "callback_data": "callback"
                        }
                    ]
                ]
            }
        }

        client.call.assert_called_once_with(
            "editMessageText",
            {**params, "message_id": 9}
        )

        client.call.reset_mock()

        client.call.side_effect = [
            TelegramError(400),
            None
        ]

        client.send(
            42,
            reply,
            message_id=9
        )

        self.assertEqual(
            client.call.call_args_list,
            [
                call(
                    "editMessageText",
                    {**params, "message_id": 9}
                ),
                call("sendMessage", params),
            ]
        )