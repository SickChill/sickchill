"""TVDB country and TMDB rating replace IMDb show metadata."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from sickchill import db
from sickchill.databases.main import AddImdbInfoTmdbId, _tmdb_id_follows_imdb_id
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
