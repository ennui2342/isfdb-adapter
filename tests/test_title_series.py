"""A printing's story series, run through the real SQL on an in-memory SQLite."""
import sqlite3
import unittest

import adapter


class Cursor:
    """PyMySQL's %s parameters (lists included) and dict rows, over SQLite."""

    def __init__(self, db):
        self.cur = db.cursor()

    def execute(self, sql, params=()):
        flat = []
        for p in params:
            many = isinstance(p, (list, tuple))
            sql = sql.replace("%s", "(" + ",".join("?" * len(p)) + ")" if many else "?", 1)
            flat.extend(p if many else [p])
        self.cur.execute(sql, flat)

    def _row(self, r):
        return r and dict(zip([c[0] for c in self.cur.description], r))

    def fetchall(self):
        return [self._row(r) for r in self.cur.fetchall()]

    def fetchone(self):
        return self._row(self.cur.fetchone())


class TitleSeriesTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE titles (title_id, title_title, title_language, title_parent, title_ttype, series_id, title_seriesnum);
            CREATE TABLE pub_content (pub_id, title_id);
            CREATE TABLE canonical_author (title_id, author_id);
            CREATE TABLE authors (author_id, author_canonical);
            CREATE TABLE pub_authors (pub_id, author_id);
            CREATE TABLE series (series_id, series_title);
            INSERT INTO series VALUES (27956, 'The Quiet War'), (5, 'A Sub-series'), (6, '&#26085;&#26412; / Nihon / Japan'), (7, 'The Murderbot Diaries');
            INSERT INTO titles VALUES
              (1601052, 'Evening''s Empires', NULL, 0, 'NOVEL', 27956, 4),
              (1601050, 'Evening''s Empires', NULL, 1601052, 'NOVEL', NULL, NULL),
              (30, 'Own Series', NULL, 1601052, 'NOVEL', 5, NULL),
              (40, 'No Series', NULL, 0, 'NOVEL', NULL, NULL),
              (50, 'Ostatnie zyczenie', 53, 0, 'COLLECTION', 5, 1),
              (51, 'The Last Wish', 17, 50, 'COLLECTION', NULL, NULL),
              (60, 'All Systems Red', 17, 0, 'SHORTFICTION', 7, 1),
              (61, 'All Systems Red', 17, 0, 'CHAPBOOK', NULL, NULL),
              (62, 'Two Stories', 17, 0, 'CHAPBOOK', NULL, NULL),
              (70, 'Original', 26, 0, 'NOVEL', 6, 2),
              (71, 'Translation', 17, 70, 'NOVEL', NULL, NULL);
            INSERT INTO pub_content VALUES (1, 1601050), (2, 1601052), (3, 30), (4, 40), (5, 51), (6, 60), (6, 61), (7, 60), (7, 62), (8, 71);
            CREATE TABLE languages (lang_id, lang_code);
        """)

    def series(self, pub_id):
        """(id, number, name) — checked the same through both paths."""
        pub = {"pub_id": pub_id, "pub_ctype": "NOVEL" if pub_id not in (6, 7) else "CHAPBOOK"}
        cur = Cursor(self.db)
        one = adapter.book_result_from_pub(cur, pub)
        many = adapter.book_results(cur, [pub])[0]
        self.assertEqual(one, many)
        return one["_isfdb_series_id"], one["_isfdb_series_num"], one["series"]

    def test_a_pen_name_variant_takes_its_main_titles_series(self):
        self.assertEqual(self.series(1), (27956, 4, "The Quiet War"))

    def test_the_printing_keeps_its_own_title_id(self):
        pub = {"pub_id": 1, "pub_ctype": "NOVEL"}
        self.assertEqual(adapter.book_results(Cursor(self.db), [pub])[0]["_isfdb_title_id"], 1601050)

    def test_a_main_titles_own_series(self):
        self.assertEqual(self.series(2), (27956, 4, "The Quiet War"))

    def test_a_variants_own_series_wins_and_never_takes_the_main_titles_number(self):
        self.assertEqual(self.series(3), (5, None, "A Sub-series"))

    def test_a_translation_takes_the_originals_series_by_its_english_name(self):
        self.assertEqual(self.series(5), (5, 1, "A Sub-series"))
        self.assertEqual(self.series(8), (6, 2, "Japan"))

    def test_a_novella_published_as_a_book_takes_the_novellas_series(self):
        self.assertEqual(self.series(6), (7, 1, "The Murderbot Diaries"))

    def test_a_book_named_otherwise_than_the_story_in_it_takes_none(self):
        self.assertEqual(self.series(7), (None, None, ""))

    def test_series_names(self):
        self.assertEqual(adapter.series_name("Neuromancer / Sprawl Trilogy"), "Neuromancer / Sprawl Trilogy")
        self.assertEqual(adapter.series_name("Saga o wied&#378;minie"), "Saga o wied\u017aminie")
        self.assertEqual(adapter.series_name(None), "")

    def test_no_series_anywhere(self):
        self.assertEqual(self.series(4), (None, None, ""))


if __name__ == "__main__":
    unittest.main()
