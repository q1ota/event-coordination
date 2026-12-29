import sqlite3

from collections import Counter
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

            button_label = (
                label
                if action == "form_locality_choice"
                else label[:60]
            )

            buttons.append(Button(button_label, token))

        self.state["actions"] = actions

        return Reply(
            text,
            tuple(buttons),
            replace=replace,
        )

    def home(self, text=""):
        self.state.clear()
        return self.bot.enrollment.home(self, text)

    def begin(
        self,
        name,
        context=None,
        *,
        values=None,
        review=False,
    ):
        fields = forms.FORMS.get(name, ())
        values = values or {}

        step = (
            len(fields)
            if review and all(
                values.get(field.key)
                for field in fields
            )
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
        return forms.choices(
            field,
            *self.bot.catalogs(field),
        )

    @staticmethod
    def locality_display_name(item, results):
        name = item["name"]

        same_region = [
            other
            for other in results
            if (
                forms.normalized(other["name"])
                == forms.normalized(name)
                and other["region_code"]
                == item["region_code"]
            )
        ]

        if len(same_region) <= 1:
            return name

        district = item.get("district")

        if district:
            district_label = district

            if not district_label.casefold().endswith("район"):
                district_label += " район"

            name += f", {district_label}"

        same_district = [
            other
            for other in same_region
            if other.get("district") == district
        ]

        if len(same_district) > 1:
            locality_type = item.get("locality_type", "")

            if locality_type:
                name += f" ({locality_type})"

        return name

    def locality_label(self, item, results):
        locality = self.locality_display_name(
            item,
            results,
        )

        region = item.get("region_name", "")

        return f"{locality}, {region}"

    def locality_options(self, results):
        items = [
            (
                self.locality_label(item, results),
                item["code"],
            )
            for item in results
            if item.get("region_name")
        ]

        counts = Counter(
            forms.normalized(label)
            for label, _ in items
        )

        return [
            (label, code)
            for label, code in items
            if counts[forms.normalized(label)] == 1
        ]

    def locality_buttons(self, form):
        results = form.get("locality_results", [])

        if not results:
            return []

        items = self.locality_options(results)

        offset = form.get("choice_offset", 0)

        buttons = [
            (
                label,
                "form_locality_choice",
                code,
            )
            for label, code in items[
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

    def choice_buttons(self, form, field, entries):
        if not entries:
            return []

        selected = form["values"].get(field.key, [])
        items = list(entries.items())

        if field.key in (
            "interests",
            "help_types",
            "direction_id",
        ):
            return [
                (
                    (
                        "✓ "
                        if (
                            field.key in forms.MULTI_FIELDS
                            and key in selected
                        )
                        else ""
                    ) + label,
                    "form_choice",
                    key,
                )
                for key, label in items
            ]

        offset = form.get("choice_offset", 0)

        buttons = [
            (
                label,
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

            lines = [
                form["context"].get("summary", title)
            ]

            for field in fields:
                shown = forms.display(
                    field,
                    values[field.key],
                    self.field_choices(field),
                )

                lines.append(
                    f"{field.label} — {shown}"
                )

            text = lines[0] + (
                "\n\n" + "\n".join(lines[1:])
                if len(lines) > 1
                else ""
            )

            options.append(
                ("Подтвердить", "form_submit")
            )

            if registration:
                options.extend(
                    (
                        label,
                        "form_review_edit",
                        index,
                    )
                    for index, label in enumerate(
                        REGISTRATION_EDITS
                    )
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
                )

                results = form.get(
                    "locality_results",
                    [],
                )

                if results:
                    text += (
                        "Выберите населённый пункт."
                    )

                    items = self.locality_options(results)

                    options.extend(
                        self.locality_buttons(form)
                    )

                    if len(items) < len(results):
                        text += (
                            "\n\nНекоторые одноимённые населённые "
                            "пункты невозможно однозначно различить "
                            "по данным справочника."
                        )

                    if len(results) == LOCALITY_SEARCH_LIMIT:
                        text += (
                            "\n\nПоказаны варианты из первых "
                            f"{LOCALITY_SEARCH_LIMIT} результатов."
                        )

                    text += (
                        "\n\nДля нового поиска введите "
                        "другое название."
                    )

                else:
                    text += (
                        "Введите название населённого пункта."
                    )

            else:
                options.extend(
                    self.choice_buttons(
                        form,
                        field,
                        entries,
                    )
                )

            value = values.get(field.key)

            if value:
                shown = forms.display(
                    field,
                    value,
                    entries,
                )

                if field.key == "photos":
                    text += (
                        f"\n\nПрикреплено фото: {len(value)}."
                    )

                    options.append(
                        (
                            "Убрать последнее фото",
                            "form_remove_photo",
                        )
                    )

                elif field.key in forms.MULTI_FIELDS:
                    text += f"\n\nВыбрано — {shown}"

                else:
                    text += (
                        f"\n\nТекущий ответ — {shown}"
                    )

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
                        "Далее"
                        if value
                        else "Без фотографий",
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
            options.append(
                ("Назад", "form_back")
            )

        options.append(
            (
                "Отменить заполнение анкеты"
                if registration
                else "Отменить",
                "cancel",
            )
        )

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

                values[field.key] = form.pop(
                    "review_edit"
                )

                form["step"] = len(fields)

            else:
                form["step"] -= 1

        elif action == "form_review_edit":
            step, = args

            form.pop("choice_offset", None)
            form.pop("locality_results", None)

            form["step"] = step

            form["review_edit"] = values[
                fields[step].key
            ]

        elif action == "form_choice_page":
            form["choice_offset"], = args

            return self.show_form(replace=True)

        elif action == "form_locality_choice":
            field = fields[form["step"]]

            if field.key != "territory_id":
                raise forms.FormInputError(
                    "Выбор населённого пункта "
                    "сейчас недоступен."
                )

            code, = args

            results = form.get(
                "locality_results",
                [],
            )

            available_codes = {
                item_code
                for _, item_code
                in self.locality_options(results)
            }

            selected = next(
                (
                    item
                    for item in results
                    if item["code"] == code
                    and code in available_codes
                ),
                None,
            )

            if selected is None:
                form.pop("locality_results", None)
                form.pop("choice_offset", None)

                raise forms.FormInputError(
                    "Этот вариант недоступен. "
                    "Введите название населённого "
                    "пункта заново."
                )

            region = selected.get("region_name")

            if not region:
                raise forms.FormInputError(
                    "Не удалось определить регион."
                )

            territory_id = self.bot.gateway.ensure_locality(
                code=selected["code"],
                region=region,
                locality=self.locality_display_name(
                    selected,
                    results,
                ),
            )

            values[field.key] = territory_id

            self.advance(form, fields)

        elif action == "form_choice":
            field = fields[form["step"]]

            key, = args

            if field.key == "territory_id":
                raise forms.FormInputError(
                    "Введите название населённого пункта."
                )

            if key not in self.field_choices(field):
                raise forms.FormInputError(
                    "Этот вариант больше недоступен. "
                    "Выберите другой."
                )

            if field.key in forms.MULTI_FIELDS:
                selected = values.get(
                    field.key,
                    [],
                )

                values[field.key] = (
                    [
                        item
                        for item in selected
                        if item != key
                    ]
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

            form.pop("locality_results", None)
            form.pop("choice_offset", None)

            if not name:
                raise forms.FormInputError(
                    "Введите название населённого пункта."
                )

            if len(name) > 200:
                raise forms.FormInputError(
                    "Слишком длинное название."
                )

            entries = {
                key: label
                for key, label
                in self.field_choices(field).items()
                if not key.startswith("kladr:")
            }

            existing = forms.find_choice(
                name,
                entries,
                locality=True,
            )

            if existing is not None:
                form["values"][field.key] = existing

                self.advance(form, fields)

                return self.show_form()

            try:
                results = search_localities(
                    name,
                    limit=LOCALITY_SEARCH_LIMIT,
                )

            except (FileNotFoundError, sqlite3.Error):
                raise forms.FormInputError(
                    "Справочник населённых пунктов "
                    "временно недоступен. "
                    "Попробуйте позже."
                ) from None

            if not results:
                raise forms.FormInputError(
                    "Населённый пункт не найден. "
                    "Проверьте название и попробуйте ещё раз."
                )

            form["locality_results"] = results
            form["choice_offset"] = 0

            return self.show_form()

        if field.key == "photos":
            photo = self.incoming.photo

            photos = form["values"].setdefault(
                "photos",
                [],
            )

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
                actor = self.bot.gateway.resolve_actor(
                    self.sender
                )

                return self.bot.work.join_screen(
                    self,
                    actor,
                    value,
                )

            form["values"][field.key] = value

            if field.key not in forms.MULTI_FIELDS:
                self.advance(form, fields)

        return self.show_form()