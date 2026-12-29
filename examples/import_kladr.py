
from pathlib import Path
import sqlite3
import struct

SOURCE = Path("data/base/KLADR.DBF")
DATABASE = Path("data/localities.sqlite")

# Типы населённых пунктов
LOCALITY_TYPES = {
    "г", "с", "д", "п", "пгт", "рп",
    "х", "ст-ца", "аул", "нп", "ст",
    "рзд", "м", "дп", "заимка",
    "починок", "ж/д_ст", "ж/д ст",
    "ж/д_рзд", "ж/д рзд",
}


def read_kladr(path):
    with path.open("rb") as file:
        header = file.read(32)

        count = struct.unpack_from("<I", header, 4)[0]
        header_size = struct.unpack_from("<H", header, 8)[0]
        record_size = struct.unpack_from("<H", header, 10)[0]

        fields = []
        offset = 1

        while True:
            descriptor = file.read(32)

            if descriptor[0] == 0x0D:
                break

            name = descriptor[:11].split(b"\0")[0].decode("ascii")
            length = descriptor[16]

            fields.append((name, offset, length))
            offset += length

        file.seek(header_size)

        for _ in range(count):
            record = file.read(record_size)

            if record[:1] == b"*":
                continue

            yield {
                name: record[start:start + length]
                .decode("cp866").strip()
                for name, start, length in fields
            }


def main():
    DATABASE.parent.mkdir(parents=True, exist_ok=True)

    with sqlite3.connect(DATABASE) as connection:

        # Создаём таблицу районов
        connection.execute("""
            CREATE TABLE IF NOT EXISTS districts (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                region_code TEXT NOT NULL
            )
        """)

        connection.execute("DELETE FROM districts")

        # Загружаем районы из КЛАДР
        for item in read_kladr(SOURCE):
            code = item["CODE"]
            locality_type = item["SOCR"].rstrip(".")

            if locality_type != "р-н":
                continue

            if not code.endswith("00"):
                continue

            connection.execute(
                """
                INSERT OR IGNORE INTO districts
                    (code, name, region_code)
                VALUES (?, ?, ?)
                """,
                (
                    code,
                    item["NAME"],
                    code[:2],
                ),
            )

        # Создаём таблицу населённых пунктов
        connection.execute("""
            CREATE TABLE IF NOT EXISTS localities (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                locality_type TEXT NOT NULL,
                region_code TEXT NOT NULL
            )
        """)

        connection.execute("DELETE FROM localities")

        total = 0

        # Загружаем населённые пункты
        for item in read_kladr(SOURCE):
            code = item["CODE"]
            locality_type = item["SOCR"].rstrip(".")

            if not code.endswith("00"):
                continue

            if locality_type not in LOCALITY_TYPES:
                continue

            connection.execute(
                """
                INSERT OR IGNORE INTO localities
                    (code, name, locality_type, region_code)
                VALUES (?, ?, ?, ?)
                """,
                (
                    code,
                    item["NAME"],
                    locality_type,
                    code[:2],
                ),
            )

            total += 1

        # Индекс для поиска по названию
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_localities_name
            ON localities(name)
        """)

        district_count = connection.execute(
            "SELECT COUNT(*) FROM districts"
        ).fetchone()[0]

        locality_count = connection.execute(
            "SELECT COUNT(*) FROM localities"
        ).fetchone()[0]

    print("Импорт завершён")
    print("Районов:", district_count)
    print("Населённых пунктов:", locality_count)
    print("База данных:", DATABASE)


def inspect_districts():
    print("\nРайоны Тверской области:")

    found = 0

    for item in read_kladr(SOURCE):
        code = item["CODE"]
        locality_type = item["SOCR"].rstrip(".")

        if (
            code.startswith("69")
            and locality_type == "р-н"
            and code.endswith("00")
        ):
            print(item["NAME"], code)
            found += 1

            if found == 10:
                break

    if found == 0:
        print("Районы не найдены")


if __name__ == "__main__":
    main()
    inspect_districts()

with sqlite3.connect(DATABASE) as db:
    rows = db.execute("""
        SELECT l.name, l.code, d.name
        FROM localities l
        JOIN districts d
          ON d.code = substr(l.code, 1, 5) || '00000000'
        LIMIT 10
    """).fetchall()

    print("\nНаселённые пункты с найденными районами:")
    for row in rows:
        print(row)

with sqlite3.connect(DATABASE) as db:
    total = db.execute(
        "SELECT COUNT(*) FROM localities"
    ).fetchone()[0]

    matched = db.execute("""
        SELECT COUNT(*)
        FROM localities l
        JOIN districts d
          ON d.code = substr(l.code, 1, 5) || '00000000'
    """).fetchone()[0]

    print("\nПроверка связи с районами:")
    print("Всего населённых пунктов:", total)
    print("Район найден:", matched)
    print("Район не найден:", total - matched)