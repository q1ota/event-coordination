
from secrets import token_urlsafe
from uuid import uuid4

from . import forms
from .locality_search import search_localities
from .model import Button, Reply


CHOICES_PER_PAGE = 6
LOCALITY_SEARCH_LIMIT = 100

REGISTRATION_EDITS = (
    "Изменить имя",
    "Изменить регион и населённый пункт",
    "Изменить дату рождения",
    "Изменить интересы",
    "Изменить варианты помощи",
)


class Dialog:
    def __init__(self, assistant, db, incoming, state):
        self.bot = assistant
        self.db = db
        self.incoming = incoming
        self.state = state

    @property
    def sender(self):
        return self.incoming.sender

    def screen(self, text, options=(), *, replace=False):
        actions = {}
        buttons = []

        for label, action, *args in options:
            token = token_urlsafe(12)
            actions[token] = [action, *args]
            buttons.append(Button(label[:60], token))

        self.state["actions"] = actions
        return Reply(text, tuple(buttons), replace=replace)

    def home(self, text=""):
        self.state.clear()
        return self.bot.enrollment.home(self, text)

    def begin(self, name, context=None, *, values=None, review=False):
        fields = forms.FORMS.get(name, ())
        values = values or {}

        step = (
            len(fields)
            if review and all(values.get(field.key) for field in fields)
            else 0
        )

        self.state["form"] = {
            "name": name,
            "context": context or {},
            "values": values,
            "step": step,
            "request_id": f"u3:{uuid4()}",
        }

        return self.show_form()

    def field_choices(self, field):
        return forms.choices(field, *self.bot.catalogs(field))

    @staticmethod
    def locality_label(item):
        district = item.get("district")
        district_text = f", {district} район" if district else ""

        return (
            f"{item['name']} ({item['locality_type']}), "
            f"регион {item['region_code']}"
            f"{district_text}, КЛАДР {item['code']}"
        )

    def locality_buttons(self, form):
        results = form.get("locality_results", [])

        if not results:
            return []

        offset = form.get("choice_offset", 0)

        buttons = [
            (
                self.locality_label(item),
                "form_locality_choice",
                item["code"],
            )
            for item in results[
                offset:offset + CHOICES_PER_PAGE
            ]
        ]

        if offset:
            buttons.append(
                (
                    "Предыдущие варианты",
                    "form_choice_page",
                    max(0, offset - CHOICES_PER_PAGE),
                )
            )

        if offset + CHOICES_PER_PAGE < len(results):
            buttons.append(
                (
                    "Ещё варианты",
                    "form_choice_page",
                    offset + CHOICES_PER_PAGE,
                )
            )

        return buttons

    def choice_buttons(self, form, field, entries):
        if not entries:
            return []

        offset = form.get("choice_offset", 0)
        selected = form["values"].get(field.key, [])
        items = list(entries.items())

        buttons = [
            (
                (
                    "✓ "
                    if field.key in forms.MULTI_FIELDS
                    and key in selected
                    else ""
                ) + label,
                "form_choice",
                key,
            )
            for key, label in items[
                offset:offset + CHOICES_PER_PAGE
            ]
        ]

        if offset:
            buttons.append(
                (
                    "Предыдущие варианты",
                    "form_choice_page",
                    max(0, offset - CHOICES_PER_PAGE),
                )
            )

        if offset + CHOICES_PER_PAGE < len(items):
            buttons.append(
                (
                    "Ещё варианты",
                    "form_choice_page",
                    offset + CHOICES_PER_PAGE,
                )
            )

        return buttons

    def show_form(self, notice="", *, replace=False):
        form = self.state["form"]
        self.bot.check_form(self, form)

        fields = forms.FORMS.get(form["name"], ())
        step = form["step"]
        values = form["values"]
        registration = form["name"] == "registration"

        options = []
        prefix = notice + "\n\n" if notice else ""

        if step == len(fields):
            title = (
                "Проверьте анкету"
                if registration
                else "Проверьте данные перед подтверждением."
            )

            lines = [form["context"].get("summary", title)]

            for field in fields:
                shown = forms.display(
                    field,
                    values[field.key],
                    self.field_choices(field),
                )
                lines.append(f"{field.label} — {shown}")

            text = lines[0] + (
                "\n\n" + "\n".join(lines[1:])
                if len(lines) > 1
                else ""
            )

            options.append(("Подтвердить", "form_submit"))

            if registration:
                options.extend(
                    (label, "form_review_edit", index)
                    for index, label in enumerate(REGISTRATION_EDITS)
                )

        else:
            field = fields[step]
            entries = self.field_choices(field)
            text = field.question

            if registration:
                text = (
                    f"Анкета · шаг {step + 1} из {len(fields)}"
                    f"\n\n{text}"
                )

            if field.key == "territory_id":
                text = (
                    f"Анкета · шаг {step + 1} из {len(fields)}\n\n"
                    if registration
                    else ""
                ) + (
                    "Выберите регион и населённый пункт.\n"
                    "Введите название населённого пункта России, "
                    "например Нижнекамск или Актаныш."
                )

                results = form.get("locality_results", [])

                if results:
                    text += (
                        "\n\nНайденные варианты. "
                        "Выберите нужный населённый пункт:"
                    )
                    options.extend(self.locality_buttons(form))

            else:
                options.extend(
                    self.choice_buttons(form, field, entries)
                )

            value = values.get(field.key)

            if value:
                shown = forms.display(field, value, entries)

                if field.key == "photos":
                    text += (
                        f"\n\nПрикреплено фото: {len(value)}."
                    )
                    options.append(
                        ("Убрать последнее фото", "form_remove_photo")
                    )

                elif field.key in forms.MULTI_FIELDS:
                    text += f"\n\nВыбрано — {shown}"

                else:
                    text += f"\n\nТекущий ответ — {shown}"

            if (
                field.key in forms.CATALOG_FIELDS
                and field.key != "territory_id"
                and not entries
            ):
                text += (
                    "\n\nСписок пока пуст. "
                    "Попросите координатора добавить варианты."
                )

            if field.key == "photos":
                options.append(
                    (
                        "Далее" if value else "Без фотографий",
                        "form_next",
                    )
                )

            elif value:
                options.append(
                    (
                        "Далее"
                        if field.key in forms.MULTI_FIELDS
                        else "Оставить ответ",
                        "form_next",
                    )
                )

        if step or "review_edit" in form:
            options.append(("Назад", "form_back"))

        options.append(("Отменить", "cancel"))

        return self.screen(
            prefix + text,
            options,
            replace=replace,
        )

    @staticmethod
    def advance(form, fields):
        form.pop("choice_offset", None)
        form.pop("locality_results", None)

        if "review_edit" in form:
            form.pop("review_edit")
            form["step"] = len(fields)
        else:
            form["step"] += 1

    def form_action(self, action, *args):
        form = self.state["form"]
        self.bot.check_form(self, form)

        fields = forms.FORMS.get(form["name"], ())
        values = form["values"]

        if action == "form_submit":
            return self.bot.submit(self, form)

        if action == "form_back":
            form.pop("choice_offset", None)
            form.pop("locality_results", None)

            if "review_edit" in form:
                field = fields[form["step"]]
                values[field.key] = form.pop("review_edit")
                form["step"] = len(fields)
            else:
                form["step"] -= 1

        elif action == "form_review_edit":
            step, = args
            form["step"] = step
            form["review_edit"] = values[fields[step].key]

        elif action == "form_choice_page":
            form["choice_offset"], = args
            return self.show_form(replace=True)

        elif action == "form_locality_choice":
            field = fields[form["step"]]

            if field.key != "territory_id":
                raise forms.FormInputError(
                    "Выбор населённого пункта сейчас недоступен."
                )

            code, = args

            selected = next(
                (
                    item
                    for item in form.get("locality_results", [])
                    if item["code"] == code
                ),
                None,
            )

            if selected is None:
                raise forms.FormInputError(
                    "Этот вариант устарел. "
                    "Введите название населённого пункта заново."
                )

            territory_id = self.bot.gateway.ensure_locality(
                code=selected["code"],
                region=f"Регион {selected['region_code']}",
                locality=(
                    f"{selected['name']} "
                    f"({selected['locality_type']}, "
                    f"{selected['district'] + ' район, ' if selected['district'] else ''}"
                    f"КЛАДР {selected['code']})"
                ),
            )

            values[field.key] = territory_id
            self.advance(form, fields)

        elif action == "form_choice":
            field = fields[form["step"]]
            key, = args

            if field.key == "territory_id":
                raise forms.FormInputError(
                    "Введите название населённого пункта для поиска."
                )

            if key not in self.field_choices(field):
                raise forms.FormInputError(
                    "Этот вариант больше недоступен. "
                    "Выберите другой."
                )

            if field.key in forms.MULTI_FIELDS:
                selected = values.get(field.key, [])

                values[field.key] = (
                    [item for item in selected if item != key]
                    if key in selected
                    else [*selected, key]
                )

                return self.show_form(replace=True)

            values[field.key] = key
            self.advance(form, fields)

        elif action == "form_next":
            field = fields[form["step"]]

            if field.key == "photos":
                values.setdefault("photos", [])

            elif not values.get(field.key):
                raise forms.FormInputError(
                    "Сначала укажите ответ."
                )

            self.advance(form, fields)

        elif action == "form_remove_photo":
            values["photos"].pop()

        return self.show_form()

    def form_input(self):
        form = self.state["form"]
        self.bot.check_form(self, form)

        fields = forms.FORMS.get(form["name"], ())

        if form["step"] == len(fields):
            return self.show_form(
                "Подтвердите данные кнопкой "
                "или выберите, что исправить."
            )

        field = fields[form["step"]]

        if field.key == "territory_id":
            name = self.incoming.text.strip()

            if not name:
                raise forms.FormInputError(
                    "Введите название населённого пункта."
                )

            entries = self.field_choices(field)

            existing = forms.find_choice(
                name,
                entries,
                locality=True,
            )

            if existing is not None:
                form["values"][field.key] = existing
                self.advance(form, fields)
                return self.show_form()

            if len(name) > 200:
                raise forms.FormInputError(
                    "Слишком длинное название."
                )

            results = search_localities(
                name,
                limit=LOCALITY_SEARCH_LIMIT,
            )

            if not results:
                form.pop("locality_results", None)
                raise forms.FormInputError(
                    "Населённый пункт не найден. "
                    "Проверьте название и попробуйте ещё раз."
                )

            form["locality_results"] = results
            form["choice_offset"] = 0

            return self.show_form(
                f"По запросу «{name}» найдено "
                f"{len(results)} вариантов"
                + (
                    " (показаны первые 100)."
                    if len(results) == LOCALITY_SEARCH_LIMIT
                    else "."
                )
            )

        if field.key == "photos":
            photo = self.incoming.photo
            photos = form["values"].setdefault("photos", [])

            if not photo or len(photos) >= 5:
                return self.show_form(
                    "Можно прикрепить до пяти фотографий."
                )

            if photo not in photos:
                photos.append(photo)

        else:
            value = forms.parse(
                field,
                self.incoming.text,
                self.field_choices(field),
                self.bot.ages,
            )

            if form["name"] == "join_code":
                actor = self.bot.gateway.resolve_actor(self.sender)
                return self.bot.work.join_screen(
                    self,
                    actor,
                    value,
                )

            form["values"][field.key] = value

            if field.key not in forms.MULTI_FIELDS:
                self.advance(form, fields)

        return self.show_form()
