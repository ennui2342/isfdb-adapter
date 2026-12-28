"""Magazines, run through the real SQL on an in-memory SQLite."""
import contextlib
import sqlite3
import unittest
from unittest import mock

from fastapi import HTTPException

import adapter
from test_title_series import Cursor


class Connection:
    def __init__(self, db):
        self.db = db

    def cursor(self):
        return contextlib.nullcontext(Cursor(self.db))


class MagazinesTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE series (series_id, series_title, series_parent);
            CREATE TABLE titles (title_id, title_title, title_language, title_parent, title_ttype, series_id, title_seriesnum);
            CREATE TABLE pub_content (pub_id, title_id);
            CREATE TABLE pubs (pub_id, pub_title, pub_year, publisher_id, pub_pages, pub_ptype, pub_ctype, pub_isbn,
                               pub_frontimage, pub_price, note_id, pub_series_id, pub_series_num, pub_catalog);
            CREATE TABLE publishers (publisher_id, publisher_name);
            CREATE TABLE notes (note_id, note_note);
            CREATE TABLE canonical_author (title_id, author_id);
            CREATE TABLE authors (author_id, author_canonical);
            CREATE TABLE pub_authors (pub_id, author_id);
            CREATE TABLE languages (lang_id, lang_code);
            INSERT INTO series VALUES (1, 'Astounding/Analog', NULL), (2, 'Analog', 1), (3, 'Analog (UK)', 1),
              (4, 'Analog Heroes', NULL);
            INSERT INTO titles VALUES
              (10, 'Analog - 1972', 17, 0, 'EDITOR', 2, NULL),
              (11, 'Analog - 1973', 17, 0, 'EDITOR', 2, NULL),
              (12, 'Analog - 1973', 17, 11, 'EDITOR', NULL, NULL),
              (13, 'Analog - 1973 (German)', 26, 11, 'EDITOR', NULL, NULL),
              (20, 'Analog UK - 1972', 17, 0, 'EDITOR', 3, NULL),
              (30, 'A Novel', 17, 0, 'NOVEL', 4, 1),
              (40, 'Cover: Analog, April 1972', 17, 0, 'COVERART', NULL, NULL);
            INSERT INTO publishers VALUES (7, 'Conde Nast');
            INSERT INTO notes VALUES (5, 'Volume 89, Number 2');
            INSERT INTO authors VALUES (70, 'Kelly Freas');
            INSERT INTO canonical_author VALUES (40, 70);
            INSERT INTO pubs VALUES
              (100, 'Analog, April 1972', '1972-04-00', 7, '180', 'digest', 'MAGAZINE', NULL, 'a.jpg', '$0.60', 5, NULL, NULL, NULL),
              (101, 'Analog, March 1973', '1973-03-00', NULL, NULL, 'digest', 'MAGAZINE', NULL, NULL, NULL, NULL, NULL, NULL, NULL),
              (102, 'Analog, undated', '0000-00-00', NULL, NULL, 'ebook', 'MAGAZINE', '9780993441370', NULL, NULL, NULL, NULL, NULL, NULL),
              (103, 'Analog, German', '1973-05-00', NULL, NULL, 'digest', 'MAGAZINE', NULL, NULL, NULL, NULL, NULL, NULL, NULL),
              (200, 'Analog UK, 1972', '1972-05-00', NULL, NULL, 'digest', 'MAGAZINE', NULL, NULL, NULL, NULL, NULL, NULL, NULL),
              (300, 'A Novel', '1990-00-00', NULL, NULL, 'pb', 'NOVEL', '0441172717', NULL, NULL, NULL, NULL, NULL, NULL);
            INSERT INTO pub_content VALUES (100, 10), (100, 40), (101, 12), (102, 11), (103, 13), (200, 20), (300, 30);
        """)
        patch = mock.patch.object(adapter, "db", lambda: contextlib.nullcontext(Connection(self.db)))
        patch.start()
        self.addCleanup(patch.stop)

    def test_search_finds_magazines_not_book_series(self):
        found = adapter.search_magazines("analog")
        self.assertEqual([m["name"] for m in found], ["Analog", "Analog (UK)"])
        self.assertEqual(found[0], {
            "id": 2, "name": "Analog", "parent": {"id": 1, "name": "Astounding/Analog"},
            "publication_count": 3, "first_year": 1972, "last_year": 1973,
        })

    def test_search_with_no_match(self):
        self.assertEqual(adapter.search_magazines("nothing"), [])

    def test_issues_in_date_order_with_those_under_a_variant_editor_record(self):
        found = adapter.magazine_issues(2)
        self.assertEqual(found["name"], "Analog")
        self.assertEqual([p["id"] for p in found["publications"]], [100, 101, 102])
        self.assertEqual(found["publications"][0], {
            "id": 100, "title": "Analog, April 1972", "date": "1972-04", "type": "MAGAZINE",
            "binding": "digest", "publisher": "Conde Nast", "price": "$0.60", "page_count": 180,
            "isbn": "", "catalog_id": "", "cover_url": "a.jpg", "cover_artists": ["Kelly Freas"],
            "note": "Volume 89, Number 2",
        })

    def test_a_book_series_or_an_unknown_one_is_not_a_magazine(self):
        for series_id in (4, 99):
            with self.assertRaises(HTTPException) as raised:
                adapter.magazine_issues(series_id)
            self.assertEqual(raised.exception.status_code, 404)

    def test_an_issues_isbn_names_its_magazine(self):
        issue = adapter.lookup_isbn("9780993441370")
        self.assertEqual((issue["_isfdb_pub_type"], issue["magazine"]), ("MAGAZINE", {"id": 2, "name": "Analog"}))

    def test_a_books_isbn_names_none(self):
        book = adapter.lookup_isbn("0441172717")
        self.assertEqual((book["_isfdb_pub_type"], book["magazine"], book["title"]), ("NOVEL", None, "A Novel"))


if __name__ == "__main__":
    unittest.main()
