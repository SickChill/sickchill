"""TVDB country and TMDB rating replace IMDb show metadata."""

from __future__ import annotations

import sqlite3
import time
import unittest
from unittest.mock import patch

from sickchill import db
from sickchill.databases.main import (
    AddImdbInfoTmdbId,
    InitialSchema,
    _recover_interrupted_imdb_info,
    _table_row_count,
    _tmdb_id_follows_imdb_id,
)
from sickchill.show.tmdbLists import TMDBListsError, fetch_series_votes
from sickchill.tv import TVShow
from tests import conftest


class FetchSeriesVotesTests(unittest.TestCase):
    def test_reads_first_tv_result(self):
        payload = {"tv_results": [{"id": 1399, "vote_average": 8.44, "vote_count": 99}, {"id": 1, "vote_average": 1, "vote_count": 1}]}
        with patch("sickchill.show.tmdbLists._api_key", return_value="key"), patch("sickchill.show.tmdbLists.helpers.getURL", return_value=payload) as get_url:
            self.assertEqual(fetch_series_votes(121361), (8.44, 99, 1399))
        self.assertEqual(get_url.call_args.kwargs["params"]["external_source"], "tvdb_id")

    def test_no_match_returns_none(self):
        with patch("sickchill.show.tmdbLists._api_key", return_value="key"), patch("sickchill.show.tmdbLists.helpers.getURL", return_value={"tv_results": []}):
            self.assertIsNone(fetch_series_votes(1))

    def test_bad_payload_raises(self):
        with (
            patch("sickchill.show.tmdbLists._api_key", return_value="key"),
            patch("sickchill.show.tmdbLists.helpers.getURL", return_value=""),
            self.assertRaises(TMDBListsError),
        ):
            fetch_series_votes(1)


class AudienceMetadataTests(conftest.SickChillTestDBCase):
    def test_rating_round_trip(self):
        show = TVShow(1, 5150, "en")
        show.name = "Audience Show"
        show._location = "/tmp/audience-show"
        show.imdb_info = {"country_codes": "us", "rating": "8.4", "votes": 1200, "tmdb_id": 1399}
        show.save_to_db()

        loaded = TVShow(1, 5150, "en")
        self.assertTrue(loaded.load_from_db())
        self.assertEqual(loaded.imdb_info.get("country_codes"), "us")
        self.assertEqual(str(loaded.imdb_info.get("rating")), "8.4")
        self.assertEqual(int(loaded.imdb_info.get("votes")), 1200)
        self.assertEqual(int(loaded.imdb_info.get("tmdb_id")), 1399)
        self.assertFalse(loaded.dirty)

        row = db.DBConnection().select("SELECT country_codes, rating, votes, tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [5150])
        self.assertEqual(row[0]["country_codes"], "us")
        self.assertEqual(row[0]["rating"], "8.4")
        self.assertEqual(int(row[0]["votes"]), 1200)
        self.assertEqual(int(row[0]["tmdb_id"]), 1399)
        self.assertEqual(str(row[0]["certificates"] or ""), "")

    def test_load_tmdb_rating_formats_one_decimal(self):
        show = TVShow(1, 5151, "en")
        show.name = "Rated Show"
        with patch("sickchill.show.tmdbLists.fetch_series_votes", return_value=(8.44, 10, 4242)):
            show.load_tmdb_rating()
        self.assertEqual(show.imdb_info.get("rating"), "8.4")
        self.assertEqual(show.imdb_info.get("votes"), 10)
        self.assertEqual(show.imdb_info.get("tmdb_id"), 4242)

    def test_missing_tmdb_match_keeps_previous_score(self):
        show = TVShow(1, 5152, "en")
        show.name = "Kept Show"
        show.imdb_info = {"rating": "7.0", "votes": 5, "country_codes": "jp", "tmdb_id": 77}
        with patch("sickchill.show.tmdbLists.fetch_series_votes", return_value=None):
            show.load_tmdb_rating()
        self.assertEqual(show.imdb_info.get("rating"), "7.0")
        self.assertEqual(show.imdb_info.get("votes"), 5)
        self.assertEqual(show.imdb_info.get("country_codes"), "jp")
        self.assertEqual(show.imdb_info.get("tmdb_id"), 77)

    def test_load_tmdb_rating_timeout_keeps_previous_score(self):
        show = TVShow(1, 5153, "en")
        show.name = "Slow Show"
        show.imdb_info = {"rating": "7.0", "votes": 5, "country_codes": "jp", "tmdb_id": 77}

        def slow_fetch(_tvdb_id):
            time.sleep(1)
            return (8.0, 9, 88)

        started = time.monotonic()
        with (
            patch("sickchill.tv._TMDB_RATING_TIMEOUT", 0.2),
            patch("sickchill.show.tmdbLists.fetch_series_votes", side_effect=slow_fetch),
        ):
            show.load_tmdb_rating()
        self.assertLess(time.monotonic() - started, 0.8)
        self.assertEqual(show.imdb_info.get("rating"), "7.0")
        self.assertEqual(show.imdb_info.get("votes"), 5)
        self.assertEqual(show.imdb_info.get("country_codes"), "jp")
        self.assertEqual(show.imdb_info.get("tmdb_id"), 77)

    def test_upgrade_moves_digit_certificates_into_tmdb_id(self):
        con = db.DBConnection()
        con.action("DROP TABLE imdb_info")
        con.action(
            "CREATE TABLE imdb_info(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?)",
            [6001, "tt6001", "Moved Show", "1399", "8.4", 10],
        )
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?)",
            [6002, "tt6002", "Rated Show", "TV-MA", "7.0", 4],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")

        with patch("sickchill.databases.main.backup_database"):
            AddImdbInfoTmdbId(con).execute()

        self.assertTrue(_tmdb_id_follows_imdb_id(con))
        self.assertEqual(con.version, (44, 9))
        moved = con.select("SELECT tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6001])[0]
        kept = con.select("SELECT tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6002])[0]
        self.assertEqual(int(moved["tmdb_id"]), 1399)
        self.assertEqual(str(moved["certificates"] or ""), "")
        self.assertEqual(int(kept["tmdb_id"] or 0), 0)
        self.assertEqual(kept["certificates"], "TV-MA")

    def test_upgrade_recovers_interrupted_imdb_info_replacement(self):
        con = db.DBConnection()
        con.action("DROP TABLE imdb_info")
        con.action(
            "CREATE TABLE imdb_info_new(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id INTEGER, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "INSERT INTO imdb_info_new (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6101, "tt6101", 1399, "Recovered Show", "", "8.4", 10],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")

        with patch("sickchill.databases.main.backup_database"):
            AddImdbInfoTmdbId(con).execute()

        self.assertTrue(_tmdb_id_follows_imdb_id(con))
        self.assertFalse(con.has_table("imdb_info_new"))
        self.assertEqual(con.version, (44, 9))
        recovered = con.select("SELECT title, tmdb_id, rating FROM imdb_info WHERE indexer_id = ?", [6101])[0]
        self.assertEqual(recovered["title"], "Recovered Show")
        self.assertEqual(int(recovered["tmdb_id"]), 1399)
        self.assertEqual(recovered["rating"], "8.4")

    def test_upgrade_recovers_when_empty_imdb_info_replaced_interrupted_table(self):
        con = db.DBConnection()
        con.action("DROP TABLE imdb_info")
        con.action(
            "CREATE TABLE imdb_info(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id INTEGER, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "CREATE TABLE imdb_info_new(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id INTEGER, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "INSERT INTO imdb_info_new (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6102, "tt6102", 1400, "Staged Show", "TV-MA", "7.1", 3],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")

        with patch("sickchill.databases.main.backup_database"):
            AddImdbInfoTmdbId(con).execute()

        self.assertFalse(con.has_table("imdb_info_new"))
        self.assertEqual(con.version, (44, 9))
        recovered = con.select("SELECT title, tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6102])[0]
        self.assertEqual(recovered["title"], "Staged Show")
        self.assertEqual(int(recovered["tmdb_id"]), 1400)
        self.assertEqual(recovered["certificates"], "TV-MA")

    def test_digit_certificate_update_preserves_existing_tmdb_id(self):
        con = db.DBConnection()
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6103, "tt6103", 55, "Linked Show", "1399", "8.0", 2],
        )
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6104, "tt6104", 0, "Moved Show", "4242", "6.5", 1],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")

        with patch("sickchill.databases.main.backup_database"):
            AddImdbInfoTmdbId(con).execute()

        linked = con.select("SELECT tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6103])[0]
        moved = con.select("SELECT tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6104])[0]
        self.assertEqual(int(linked["tmdb_id"]), 55)
        self.assertEqual(str(linked["certificates"] or ""), "")
        self.assertEqual(int(moved["tmdb_id"]), 4242)
        self.assertEqual(str(moved["certificates"] or ""), "")
        self.assertEqual(con.version, (44, 9))

    def test_skipped_certificate_write_does_not_clear_source_value(self):
        con = db.DBConnection()
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6105, "tt6105", 0, "Skipped Show", "1399", "8.0", 2],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")
        real_action = con.action

        def skip_certificate_update(query, args=None, fetchall=False, fetchone=False):
            if str(query).lstrip().upper().startswith("UPDATE IMDB_INFO SET"):
                return []
            return real_action(query, args, fetchall=fetchall, fetchone=fetchone)

        with patch("sickchill.databases.main.backup_database"), patch.object(con, "action", side_effect=skip_certificate_update):
            AddImdbInfoTmdbId(con).execute()

        row = con.select("SELECT tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6105])[0]
        self.assertEqual(int(row["tmdb_id"] or 0), 0)
        self.assertEqual(str(row["certificates"]), "1399")
        self.assertEqual(con.version, (44, 8))

    def test_upgrade_database_skipped_certificate_write_does_not_reconcile_version(self):
        con = db.DBConnection()
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6106, "tt6106", 0, "Reconcile Show", "1399", "8.0", 2],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")
        real_action = con.action

        def skip_certificate_update(query, args=None, fetchall=False, fetchone=False):
            if str(query).lstrip().upper().startswith("UPDATE IMDB_INFO SET"):
                return []
            return real_action(query, args, fetchall=fetchall, fetchone=fetchone)

        with patch("sickchill.databases.main.backup_database"), patch.object(con, "action", side_effect=skip_certificate_update):
            db.upgrade_database(con, InitialSchema)

        row = con.select("SELECT tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6106])[0]
        self.assertEqual(int(row["tmdb_id"] or 0), 0)
        self.assertEqual(str(row["certificates"]), "1399")
        self.assertEqual(con.version, (44, 8))

    def test_failed_certificate_read_does_not_advance_version(self):
        con = db.DBConnection()
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6111, "tt6111", 0, "Unread Show", "1399", "8.0", 2],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")
        real_select = con.select

        def fail_certificate_read(query, args=None):
            if "NOT GLOB" in str(query):
                return []
            return real_select(query, args)

        with (
            patch("sickchill.databases.main.backup_database"),
            patch.object(con, "select", side_effect=fail_certificate_read),
            self.assertRaises(sqlite3.OperationalError),
        ):
            db.upgrade_database(con, InitialSchema)

        row = con.select("SELECT tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6111])[0]
        self.assertEqual(int(row["tmdb_id"] or 0), 0)
        self.assertEqual(str(row["certificates"]), "1399")
        self.assertEqual(con.version, (44, 8))

    def test_table_row_count_raises_when_select_returns_no_rows(self):
        con = db.DBConnection()
        real_select = con.select

        def empty_count(query, args=None):
            if "COUNT(*)" in str(query):
                return []
            return real_select(query, args)

        with patch.object(con, "select", side_effect=empty_count), self.assertRaises(sqlite3.OperationalError):
            _table_row_count(con, "imdb_info")
        self.assertGreaterEqual(_table_row_count(con, "imdb_info"), 0)

    def test_recovery_raises_when_staged_schema_inspection_fails(self):
        con = db.DBConnection()
        con.action("DROP TABLE imdb_info")
        con.action(
            "CREATE TABLE imdb_info_new(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id INTEGER, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "INSERT INTO imdb_info_new (indexer_id, imdb_id, tmdb_id, title) VALUES (?, ?, ?, ?)",
            [6107, "tt6107", 1399, "Inspect Show"],
        )
        real_select = con.select

        def fail_table_info(query, args=None):
            if "table_info" in str(query).lower():
                return []
            return real_select(query, args)

        with patch.object(con, "select", side_effect=fail_table_info), self.assertRaises(sqlite3.OperationalError):
            _recover_interrupted_imdb_info(con)
        self.assertTrue(con.has_table("imdb_info_new"))
        self.assertEqual(con.select("SELECT title FROM imdb_info_new WHERE indexer_id = ?", [6107])[0]["title"], "Inspect Show")

    def test_recovery_drops_staged_table_when_schema_is_invalid(self):
        con = db.DBConnection()
        con.action("DROP TABLE imdb_info")
        con.action(
            "CREATE TABLE imdb_info_new(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "INSERT INTO imdb_info_new (indexer_id, imdb_id, title) VALUES (?, ?, ?)",
            [6108, "tt6108", "Invalid Stage"],
        )

        _recover_interrupted_imdb_info(con)

        self.assertFalse(con.has_table("imdb_info_new"))

    def test_recovery_restores_staged_rows_missing_from_active_table(self):
        con = db.DBConnection()
        con.action("DROP TABLE imdb_info")
        con.action(
            "CREATE TABLE imdb_info(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "CREATE TABLE imdb_info_new(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id INTEGER, title TEXT, year NUMERIC, "
            "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
            "rating TEXT, votes INTEGER, last_update NUMERIC)"
        )
        con.action(
            "INSERT INTO imdb_info_new (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6109, "tt6109", 1399, "Staged Only", "", "8.4", 10],
        )
        con.action(
            "INSERT INTO imdb_info_new (indexer_id, imdb_id, tmdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [6110, "tt6110", 1400, "Staged Copy", "TV-MA", "7.1", 3],
        )
        con.action(
            "INSERT INTO imdb_info (indexer_id, imdb_id, title, certificates, rating, votes) VALUES (?, ?, ?, ?, ?, ?)",
            [6110, "tt6110", "Old App Write", "TV-MA", "7.1", 3],
        )
        con.action("UPDATE db_version SET db_minor_version = 8")

        with patch("sickchill.databases.main.backup_database"):
            AddImdbInfoTmdbId(con).execute()

        restored = con.select("SELECT title, tmdb_id, certificates FROM imdb_info WHERE indexer_id = ?", [6109])[0]
        rewritten = con.select("SELECT title FROM imdb_info WHERE indexer_id = ?", [6110])[0]
        self.assertEqual(restored["title"], "Staged Only")
        self.assertEqual(int(restored["tmdb_id"]), 1399)
        self.assertEqual(str(restored["certificates"] or ""), "")
        self.assertEqual(rewritten["title"], "Old App Write")
        self.assertFalse(con.has_table("imdb_info_new"))
        self.assertEqual(con.version, (44, 9))
