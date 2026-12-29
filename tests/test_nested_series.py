"""Series inside series, run through the real SQL on an in-memory SQLite."""
import contextlib
import sqlite3
import unittest
from unittest import mock

from fastapi import HTTPException

import adapter
from test_magazines import Connection


class NestedSeriesTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE series (series_id, series_title, series_parent, series_parent_position);
            CREATE TABLE titles (title_id, title_title, title_language, title_ttype, title_copyright, series_id, title_seriesnum);
            CREATE TABLE pub_content (pub_id, title_id);
            CREATE TABLE pubs (pub_id, pub_year, pub_frontimage);
            CREATE TABLE canonical_author (title_id, author_id);
            CREATE TABLE authors (author_id, author_canonical);
            CREATE TABLE languages (lang_id, lang_code);
            INSERT INTO series VALUES (241, 'Vorkosigan Universe', NULL, NULL), (628, 'Cordelia', 241, NULL),
              (242, 'Miles', 241, 2), (243, 'Miles, Inner', 242, 1), (900, 'Loop A', 901, 1), (901, 'Loop B', 900, 1);
            INSERT INTO languages VALUES (17, 'eng');
            INSERT INTO titles VALUES
              (1, 'Shards of Honor', 17, 'NOVEL', '1986-06-00', 628, 1),
              (2, 'The Vor Game', 17, 'NOVEL', '1990-09-00', 243, 2),
              (3, 'Test of Honor', 17, 'OMNIBUS', '1987-00-00', 241, NULL),
              (4, 'A Story', 17, 'SHORTFICTION', '1987-00-00', 242, NULL);
            INSERT INTO authors VALUES (70, 'Lois McMaster Bujold');
            INSERT INTO canonical_author VALUES (1, 70), (2, 70);
            INSERT INTO pubs VALUES (11, '1991-00-00', 'later.jpg'), (10, '1986-06-00', 'first.jpg'), (12, '1986-01-00', '');
            INSERT INTO pub_content VALUES (11, 1), (10, 1), (12, 1);
        """)
        patch = mock.patch.object(adapter, "db", lambda: contextlib.nullcontext(Connection(self.db)))
        patch.start()
        self.addCleanup(patch.stop)

    def titles(self, *args, **kwargs):
        return [(v["title"], v["series_id"]) for v in adapter.series_volumes(*args, **kwargs)]

    def test_a_series_alone_is_only_its_own_titles(self):
        self.assertEqual(self.titles(241), [("Test of Honor", 241)])
        with self.assertRaises(HTTPException):
            adapter.series_volumes(242)

    def test_nested_adds_every_series_inside_at_any_depth(self):
        self.assertEqual(self.titles(241, nested=True),
                         [("Shards of Honor", 628), ("The Vor Game", 243), ("Test of Honor", 241)])

    def test_a_volume_has_its_first_cover_its_authors_and_its_type(self):
        self.assertEqual(adapter.series_volumes(628), [{
            "position": 1.0, "title": "Shards of Honor", "release_date": "1986-06", "cover_url": "first.jpg",
            "external_id": "1", "language": "eng", "authors": ["Lois McMaster Bujold"], "type": "NOVEL", "series_id": 628,
        }])

    def test_parents_climbs_to_the_top_once_each(self):
        found = adapter.series_parents(adapter.SeriesIds(ids=[243, 628, 12345]))["series"]
        self.assertEqual([(s["id"], s["parent_id"], s["parent_position"]) for s in found],
                         [(241, None, None), (242, 241, 2), (243, 242, 1), (628, 241, None)])

    def test_a_loop_in_the_data_ends(self):
        self.assertEqual(len(adapter.series_parents(adapter.SeriesIds(ids=[900]))["series"]), 2)
        with self.assertRaises(HTTPException):
            adapter.series_volumes(900, nested=True)

    def test_parents_missing_at_different_depths_end(self):
        self.db.executescript("INSERT INTO series VALUES (800, 'A', 998, 1), (801, 'B', 802, 1), (802, 'C', 999, 1);")
        found = adapter.series_parents(adapter.SeriesIds(ids=[800, 801]))["series"]
        self.assertEqual([s["id"] for s in found], [800, 801, 802])


if __name__ == "__main__":
    unittest.main()
