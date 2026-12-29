import sqlite3
import struct
from contextlib import closing
from pathlib import Path


SOURCE = Path("data/base/KLADR.DBF")
DATABASE = Path("data/localities.sqlite")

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

        if len(header) != 32:
            raise ValueError("Некорректный заголовок DBF")

        count = struct.unpack_from("<I", header, 4)[0]
        header_size = struct.unpack_from("<H", header, 8)[0]
        record_size = struct.unpack_from("<H", header, 10)[0]

        fields = []
        offset = 1

        while True:
            descriptor = file.read(32)

            if not descriptor:
                raise ValueError("Некорректное описание полей DBF")

            if descriptor[0] == 0x0D:
                break

            name = descriptor[:11].split(b"\0")[0].decode("ascii")
            length = descriptor[16]

            fields.append((name, offset, length))
            offset += length

        file.seek(header_size)

        for _ in range(count):
            record = file.read(record_size)

            if len(record) != record_size:
                raise ValueError("Неполная запись DBF")

            if record[:1] == b"*":
                continue

            yield {
                name: record[start:start + length]
                .decode("cp866").strip()
                for name, start, length in fields
            }


def format_region_name(name, region_type):
    name = name.strip()
    region_type = region_type.casefold().rstrip(".")
    normalized = name.casefold()

    if region_type == "респ":
        if "республика" not in normalized:
            return f"Республика {name}"

    elif region_type == "обл":
        if "область" not in normalized:
            return f"{name} область"

    elif region_type == "край":
        if "край" not in normalized:
            return f"{name} край"

    elif region_type in {"ао", "авт. окр", "авт.окр"}:
        if "автономный округ" not in normalized:
            return f"{name} автономный округ"

    elif region_type in {"аобл", "авт. обл"}:
        if "автономная область" not in normalized:
            return f"{name} автономная область"

    return name


def main():
    if not SOURCE.is_file():
        raise FileNotFoundError(
            f"Файл КЛАДР не найден: {SOURCE}"
        )

    DATABASE.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    with closing(sqlite3.connect(DATABASE)) as db, db:
        db.execute("BEGIN")

        db.execute("""
            CREATE TABLE IF NOT EXISTS regions (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS districts (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                region_code TEXT NOT NULL
            )
        """)

        db.execute("""
            CREATE TABLE IF NOT EXISTS localities (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                locality_type TEXT NOT NULL,
                region_code TEXT NOT NULL
            )
        """)

        db.execute("DELETE FROM localities")
        db.execute("DELETE FROM districts")
        db.execute("DELETE FROM regions")

        for item in read_kladr(SOURCE):
            code = item["CODE"]
            name = item["NAME"]
            locality_type = item["SOCR"].rstrip(".").casefold()

            if len(code) != 13 or not code.isdigit():
                continue

            if not code.endswith("00"):
                continue

            region_code = code[:2]

            # Добавляем названия регионов.
            if code[2:] == "0" * 11:
                region_name = format_region_name(
                    name,
                    locality_type
                )

                db.execute(
                    """
                    INSERT OR IGNORE INTO regions (code, name)
                    VALUES (?, ?)
                    """,
                    (region_code, region_name)
                )

            # Добавляем районы.
            if locality_type == "р-н":
                db.execute(
                    """
                    INSERT OR IGNORE INTO districts
                        (code, name, region_code)
                    VALUES (?, ?, ?)
                    """,
                    (code, name, region_code)
                )

            # Добавляем населённые пункты.
            if locality_type in LOCALITY_TYPES:
                db.execute(
                    """
                    INSERT OR IGNORE INTO localities
                        (code, name, locality_type, region_code)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        code,
                        name,
                        locality_type,
                        region_code
                    )
                )

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_localities_name
            ON localities(name)
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_localities_region
            ON localities(region_code)
        """)

        region_count = db.execute(
            "SELECT COUNT(*) FROM regions"
        ).fetchone()[0]

        district_count = db.execute(
            "SELECT COUNT(*) FROM districts"
        ).fetchone()[0]

        locality_count = db.execute(
            "SELECT COUNT(*) FROM localities"
        ).fetchone()[0]

        if not region_count or not locality_count:
            raise ValueError(
                "Справочник не содержит регионов или населённых пунктов"
            )

        missing_regions = db.execute("""
            SELECT DISTINCT l.region_code
            FROM localities AS l
            LEFT JOIN regions AS r
                ON r.code = l.region_code
            WHERE r.code IS NULL
            ORDER BY l.region_code
        """).fetchall()

    print("Импорт завершён")
    print("Регионов:", region_count)
    print("Районов:", district_count)
    print("Населённых пунктов:", locality_count)
    print("База данных:", DATABASE)

    if missing_regions:
        print(
            "Коды регионов без названия:",
            ", ".join(row[0] for row in missing_regions)
        )


if __name__ == "__main__":
    main()