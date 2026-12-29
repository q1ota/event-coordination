"""Поиск населённых пунктов в локальном справочнике КЛАДР."""

import sqlite3
from contextlib import closing
from pathlib import Path


DATABASE = Path("data/localities.sqlite")


def normalize_name(value: str) -> str:
    """Приводит название к единому виду."""

    return " ".join(
        value.casefold().replace("ё", "е").split()
    )


def search_localities(name: str, limit: int = 20) -> list[dict]:
    """Ищет населённые пункты и возвращает названия регионов."""

    name = normalize_name(name)

    if not name:
        return []

    if not DATABASE.is_file():
        raise FileNotFoundError(
            f"Справочник населённых пунктов не найден: {DATABASE}"
        )

    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit должен быть от 1 до 100")

    with closing(sqlite3.connect(DATABASE)) as db:
        db.row_factory = sqlite3.Row

        db.create_function(
            "normalize_ru",
            1,
            normalize_name,
            deterministic=True,
        )

        rows = db.execute(
            """
            SELECT
                l.code,
                l.name,
                l.locality_type,
                l.region_code,
                r.name AS region_name,
                d.name AS district
            FROM localities AS l
            LEFT JOIN regions AS r
                ON r.code = l.region_code
            LEFT JOIN districts AS d
                ON d.code = substr(l.code, 1, 5) || '00000000'
            WHERE normalize_ru(l.name) = ?
            ORDER BY r.name, d.name, l.code
            LIMIT ?
            """,
            (name, limit),
        ).fetchall()

    return [dict(row) for row in rows]