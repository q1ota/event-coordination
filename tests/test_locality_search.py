import sqlite3
import unittest

from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from event_coordination.bot.locality_search import (
    normalize_name,
    search_localities,
)


class LocalitySearchTests(unittest.TestCase):

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)

        self.database = (
            Path(folder.name) / "localities.sqlite"
        )

        with closing(sqlite3.connect(self.database)) as db, db:

            db.executescript("""
                CREATE TABLE regions (
                    code TEXT PRIMARY KEY,
                    region_code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL
                );

                CREATE TABLE districts (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    region_code TEXT NOT NULL
                );

                CREATE TABLE localities (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    locality_type TEXT NOT NULL,
                    region_code TEXT NOT NULL
                );
            """)

            db.executemany(
                """
                INSERT INTO regions (
                    code,
                    region_code,
                    name
                )
                VALUES (?, ?, ?)
                """,
                [
                    (
                        "16",
                        "16",
                        "Республика Татарстан",
                    ),
                    (
                        "69",
                        "69",
                        "Тверская область",
                    ),
                    (
                        "50",
                        "50",
                        "Московская область",
                    ),
                    (
                        "02",
                        "02",
                        "Республика Башкортостан",
                    ),
                ],
            )

            db.executemany(
                """
                INSERT INTO districts (
                    code,
                    name,
                    region_code
                )
                VALUES (?, ?, ?)
                """,
                [
                    (
                        "1603100000000",
                        "Нижнекамский",
                        "16",
                    ),
                    (
                        "6900100000000",
                        "Калининский",
                        "69",
                    ),
                    (
                        "6900200000000",
                        "Андреапольский",
                        "69",
                    ),
                ],
            )

            db.executemany(
                """
                INSERT INTO localities (
                    code,
                    name,
                    locality_type,
                    region_code
                )
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        "1603100100000",
                        "Нижнекамск",
                        "г",
                        "16",
                    ),
                    (
                        "1600000100000",
                        "Казань",
                        "г",
                        "16",
                    ),
                    (
                        "6900100000100",
                        "Горка",
                        "д",
                        "69",
                    ),
                    (
                        "6900200000100",
                        "Горка",
                        "д",
                        "69",
                    ),
                    (
                        "5000000000100",
                        "Горка",
                        "д",
                        "50",
                    ),
                    (
                        "5000000000200",
                        "Берёзовка",
                        "с",
                        "50",
                    ),
                    (
                        "5000000000300",
                        "Новый Городок",
                        "п",
                        "50",
                    ),
                    (
                        "0200000300000",
                        "Нефтекамск",
                        "г",
                        "02",
                    ),
                ],
            )

            db.execute("""
                CREATE INDEX idx_localities_name
                ON localities(name)
            """)

        database_patch = patch(
            "event_coordination.bot.locality_search.DATABASE",
            self.database,
        )

        database_patch.start()
        self.addCleanup(database_patch.stop)

    def test_find_nizhnekamsk(self):
        results = search_localities("Нижнекамск")

        self.assertEqual(len(results), 1)

        self.assertEqual(
            results[0]["name"],
            "Нижнекамск",
        )

        self.assertEqual(
            results[0]["code"],
            "1603100100000",
        )

        self.assertEqual(
            results[0]["region_code"],
            "16",
        )

        self.assertEqual(
            results[0]["region_name"],
            "Республика Татарстан",
        )

        self.assertEqual(
            results[0]["locality_type"],
            "г",
        )

        self.assertEqual(
            results[0]["district"],
            "Нижнекамский",
        )

    def test_find_neftekamsk(self):
        results = search_localities("Нефтекамск")

        self.assertEqual(len(results), 1)

        self.assertEqual(
            results[0]["name"],
            "Нефтекамск",
        )

        self.assertEqual(
            results[0]["region_code"],
            "02",
        )

        self.assertEqual(
            results[0]["region_name"],
            "Республика Башкортостан",
        )

        self.assertEqual(
            results[0]["code"],
            "0200000300000",
        )

    def test_case_insensitive_search(self):
        expected = search_localities("Нижнекамск")

        self.assertEqual(len(expected), 1)

        for name in (
            "нижнекамск",
            "НИЖНЕКАМСК",
            "НиЖнЕкАмСк",
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    search_localities(name),
                    expected,
                )

    def test_extra_spaces(self):
        self.assertEqual(
            search_localities("   Нижнекамск   "),
            search_localities("Нижнекамск"),
        )

    def test_multiple_spaces_inside_name(self):
        self.assertEqual(
            search_localities("  Новый   Городок  "),
            search_localities("Новый Городок"),
        )

    def test_yo_and_e_are_equivalent(self):
        self.assertEqual(
            search_localities("Берёзовка"),
            search_localities("Березовка"),
        )

        self.assertEqual(
            len(search_localities("Березовка")),
            1,
        )

    def test_same_name_in_different_regions(self):
        results = search_localities("Горка")

        self.assertEqual(len(results), 3)

        region_codes = {
            item["region_code"]
            for item in results
        }

        region_names = {
            item["region_name"]
            for item in results
        }

        self.assertEqual(
            region_codes,
            {"50", "69"},
        )

        self.assertEqual(
            region_names,
            {
                "Московская область",
                "Тверская область",
            },
        )

    def test_same_name_in_different_districts(self):
        results = search_localities("Горка")

        districts = {
            item["district"]
            for item in results
            if item["region_code"] == "69"
        }

        self.assertEqual(
            districts,
            {
                "Калининский",
                "Андреапольский",
            },
        )

    def test_same_name_has_distinct_codes(self):
        results = search_localities("Горка")

        codes = {
            item["code"]
            for item in results
        }

        self.assertEqual(len(results), 3)
        self.assertEqual(len(codes), 3)

    def test_locality_without_district(self):
        results = search_localities("Казань")

        self.assertEqual(len(results), 1)

        self.assertIsNone(
            results[0]["district"]
        )

        self.assertEqual(
            results[0]["region_name"],
            "Республика Татарстан",
        )

    def test_all_localities_have_region_names(self):
        for name in (
            "Казань",
            "Нижнекамск",
            "Нефтекамск",
            "Горка",
            "Берёзовка",
        ):
            with self.subTest(name=name):

                results = search_localities(name)

                self.assertTrue(results)

                for item in results:
                    self.assertIsInstance(
                        item["region_name"],
                        str,
                    )

                    self.assertTrue(
                        item["region_name"].strip()
                    )

                    self.assertFalse(
                        item["region_name"].isdigit()
                    )

    def test_unknown_locality(self):
        results = search_localities(
            "НесуществующийНаселённыйПункт"
        )

        self.assertEqual(results, [])

    def test_empty_query(self):
        self.assertEqual(
            search_localities(""),
            [],
        )

        self.assertEqual(
            search_localities("   "),
            [],
        )

    def test_search_limit(self):
        results = search_localities(
            "Горка",
            limit=2,
        )

        self.assertEqual(len(results), 2)

    def test_invalid_limit(self):
        for limit in (
            0,
            -1,
            101,
            2.5,
            "10",
            True,
            False,
        ):
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    search_localities(
                        "Горка",
                        limit=limit,
                    )

    def test_missing_database(self):
        missing_database = self.database.with_name(
            "missing.sqlite"
        )

        with patch(
            "event_coordination.bot.locality_search.DATABASE",
            missing_database,
        ):
            with self.assertRaises(FileNotFoundError):
                search_localities("Нижнекамск")

        self.assertFalse(
            missing_database.exists()
        )

    def test_sql_injection_is_not_executed(self):
        results = search_localities(
            "' OR 1=1 --"
        )

        self.assertEqual(results, [])

        self.assertEqual(
            len(search_localities("Нижнекамск")),
            1,
        )

    def test_normalize_name(self):
        self.assertEqual(
            normalize_name("  БЕРЁЗОВКА  "),
            "березовка",
        )

        self.assertEqual(
            normalize_name("  Новый   Городок  "),
            "новый городок",
        )


if __name__ == "__main__":
    unittest.main()