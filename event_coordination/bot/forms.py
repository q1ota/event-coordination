"""Fields, choices and validation for resumable conversational forms."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

from ..errors import ValidationError
from ..identity.policy import age_on
from ..validation import timestamp


class FormInputError(ValueError):
    pass


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    question: str
    maximum: int = 1000


REASON = Field(
    "reason",
    "Причина",
    "Укажите причину решения."
)

USER = Field(
    "user_id",
    "Код участника",
    "Вставьте код участника. Его можно скопировать из «Мой профиль»."
)

HELP_OPTIONS = {
    "организация": "Организация",
    "фото и видео": "Фото и видео",
    "транспорт": "Транспорт",
    "общение с участниками": "Общение с участниками",
    "подготовка материалов": "Подготовка материалов",
    "поиск площадок": "Поиск площадок",
    "техническая поддержка": "Техническая поддержка",
    "информационное продвижение": "Информационное продвижение",
    "проведение мероприятий": "Проведение мероприятий",
    "дизайн и оформление": "Дизайн и оформление",
}

TERRITORY = Field(
    "territory_id",
    "Регион и населённый пункт",
    "Введите название населённого пункта."
)

MULTI_FIELDS = {"interests", "help_types"}

FORMS = {
    "registration": (
        Field(
            "display_name",
            "Имя",
            "Введите имя, как к вам обращаться.",
            150
        ),
        TERRITORY,
        Field(
            "birth_date",
            "Дата рождения",
            "Введите дату рождения в формате ДД.ММ.ГГГГ."
        ),
        Field(
            "interests",
            "Интересы",
            "Выберите интересующие вас направления деятельности. "
            "Можно выбрать несколько вариантов или написать названия через запятую. "
            "Затем нажмите «Далее»."
        ),
        Field(
            "help_types",
            "Чем могу помочь",
            "Чем вы готовы помочь на мероприятиях? "
            "Выберите один или несколько вариантов либо напишите свой ответ. "
            "Затем нажмите «Далее»."
        ),
    ),

    "propose": (
        Field(
            "title",
            "Название",
            "Введите название мероприятия.",
            200
        ),
        Field(
            "place",
            "Место",
            "Укажите место проведения.",
            500
        ),
        Field(
            "starts_at",
            "Начало",
            "Укажите дату, время и смещение от UTC. "
            "Например, 10.06.2027 15:30 +03:00."
        ),
        TERRITORY,
        Field(
            "direction_id",
            "Тема",
            "Выберите направление мероприятия."
        ),
        Field(
            "purpose",
            "Цель",
            "Расскажите, зачем вы хотите провести мероприятие."
        ),
        Field(
            "needed_help",
            "Какая помощь нужна",
            "Укажите, какая помощь нужна для мероприятия."
        ),
    ),

    "appeal": (
        Field(
            "body",
            "Обращение",
            "Напишите, с чем вам нужна помощь координатора."
        ),
    ),

    "join_code": (
        Field(
            "event_id",
            "Код мероприятия",
            "Вставьте код мероприятия, который дал ответственный."
        ),
    ),

    "approve": (
        Field(
            "owner_id",
            "Код ответственного",
            "Вставьте код участника, который будет главным ответственным."
        ),
    ),

    "reject": (REASON,),

    "invite": (USER,),

    "member_reject": (REASON,),

    "assign": (
        Field(
            "title",
            "Задание",
            "Напишите, что нужно сделать.",
            200
        ),
        USER,
        Field(
            "due_at",
            "Срок",
            "Укажите срок выполнения задания. "
            "Например, 10.06.2027 15:30 +03:00."
        ),
    ),

    "task_help": (
        Field(
            "note",
            "Какая помощь нужна",
            "Расскажите, чем ответственный может помочь."
        ),
    ),

    "report": (
        Field(
            "body",
            "Результаты",
            "Кратко опишите, как прошло мероприятие и что получилось."
        ),
        Field(
            "photos",
            "Фотографии",
            "Прикрепите до пяти фото по одному. "
            "Фотографии можно пропустить."
        ),
    ),

    "cancel_event": (REASON,),

    "complete_cancel": (
        Field(
            "cancel_remaining_reason",
            "Причина отмены заданий",
            "Объясните, почему нужно отменить открытые задания."
        ),
    ),

    "admit": (REASON,),

    "admission_reject": (REASON,),

    "parent_review_accept": (
        Field(
            "verification_ref",
            "Код проверки",
            "Введите код проведённой проверки.",
            200
        ),
        REASON,
    ),

    "parent_review_reject": (REASON,),
}


CATALOG_FIELDS = {
    "territory_id",
    "direction_id",
    "interests"
}


LOCAL_TIME = re.compile(
    r"([0-9]{1,2})\.([0-9]{1,2})\.([0-9]{4})"
    r"\s+([0-9]{2}:[0-9]{2})"
    r"\s*([+-][0-9]{2}:[0-9]{2})"
)

LOCAL_DATE = re.compile(
    r"([0-9]{1,2})[./-]([0-9]{1,2})[./-]([0-9]{4})"
)


def choices(field, territories, directions):
    if field.key == "territory_id":
        return territories

    if field.key in {"direction_id", "interests"}:
        return directions

    if field.key == "help_types":
        return HELP_OPTIONS

    return {}


def format_datetime(value):
    parsed = datetime.fromisoformat(value)
    offset = parsed.strftime("%z")

    return f"{parsed:%d.%m.%Y %H:%M} {offset[:3]}:{offset[3:]}"


def format_date(value):
    return date.fromisoformat(value).strftime("%d.%m.%Y")


def display(field, value, entries):
    if field.key == "birth_date":
        return format_date(value)

    if field.key in {"starts_at", "due_at"}:
        return format_datetime(value)

    if field.key == "photos":
        return f"{len(value)} фото"

    if isinstance(value, list):
        return ", ".join(
            entries.get(item, item)
            for item in value
        )

    return entries.get(value, value)


def normalized(value):
    return " ".join(
        value.casefold().replace("ё", "е").split()
    )


def find_choice(value, entries, *, locality=False):
    label = normalized(value)
    matches = []

    for key, name in entries.items():
        if label in (
            normalized(key),
            normalized(name)
        ):
            matches.append(key)

        elif (
            locality
            and label == normalized(
                name.rsplit(", ", 1)[-1]
            )
        ):
            matches.append(key)

    if len(matches) == 1:
        return matches[0]

    if matches:
        raise FormInputError(
            "У нескольких населённых пунктов такое название. "
            "Выберите нужный вариант кнопкой или напишите "
            "регион и населённый пункт целиком."
        )

    return None


def parse(field, value, entries, ages):
    value = value.strip()

    if not value:
        raise FormInputError(
            "Напишите ответ или выберите вариант кнопкой."
        )

    if len(value) > field.maximum:
        raise FormInputError(
            f"Сократите ответ до {field.maximum} символов."
        )

    if field.key in {
        "event_id",
        "owner_id",
        "user_id"
    }:
        try:
            return str(UUID(value))

        except ValueError:
            raise FormInputError(
                "Скопируйте и вставьте код целиком."
            ) from None

    if field.key in {"starts_at", "due_at"}:
        local = LOCAL_TIME.fullmatch(value)

        try:
            if local:
                day, month, year, time, offset = local.groups()

                if int(offset[-2:]) >= 60:
                    raise ValueError

                value = (
                    f"{year}-{month.zfill(2)}-{day.zfill(2)}"
                    f"T{time}{offset}"
                )

            timestamp(value, field.key)

            return datetime.fromisoformat(value).isoformat()

        except (ValidationError, ValueError):
            raise FormInputError(
                "Укажите дату, время и смещение от UTC. "
                "Например, 10.06.2027 15:30 +03:00."
            ) from None

    if field.key == "birth_date":
        local = LOCAL_DATE.fullmatch(value)

        if local:
            day, month, year = local.groups()

            value = (
                f"{year}-{month.zfill(2)}-{day.zfill(2)}"
            )

        try:
            if not re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}",
                value
            ):
                raise ValueError

            birth_date = date.fromisoformat(value)
            age = age_on(birth_date)

        except ValueError:
            raise FormInputError(
                "Введите существующую дату рождения "
                "в порядке день, месяц, год."
            ) from None

        if not ages.allows_registration(age):
            raise FormInputError(
                f"Регистрация доступна с {ages.minimum_age} лет."
            )

        return birth_date.isoformat()

    if field.key in {
        "territory_id",
        "direction_id"
    }:
        selected = find_choice(
            value,
            entries,
            locality=field.key == "territory_id"
        )

        if selected is None:
            raise FormInputError(
                "Выберите вариант кнопкой "
                "или напишите название из списка."
            )

        return selected

    if field.key in MULTI_FIELDS:
        values = []

        for item in re.split(r"[,\n]+", value):
            item = item.strip()

            if not item:
                continue

            selected = find_choice(
                item,
                entries
            )

            if (
                selected is None
                and field.key == "interests"
            ):
                raise FormInputError(
                    f"«{item[:60]}» нет в списке тем. "
                    "Выберите тему кнопкой или напишите её название."
                )

            values.append(
                selected or item
            )

        if not values:
            raise FormInputError(
                "Выберите хотя бы один вариант "
                "или напишите ответ."
            )

        return list(dict.fromkeys(values))

    return value