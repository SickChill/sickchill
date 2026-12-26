"""Startup show loading hydrates from batched tv_shows, imdb_info, and next-airdate rows."""

from datetime import timedelta

from SickChill import SickChill
from sickchill import db, settings
from sickchill.common import UNAIRED, WANTED
from sickchill.helper.network_timezones import sc_today
from sickchill.tv import TVShow
from tests import conftest


def _save_show(indexer_id, name):
    show = TVShow(1, indexer_id, "en")
    show.name = name
    show.save_to_db()
    return show


def _save_episode(show, season, episode, status, airdate):
    episode_object = show.get_episode(season, episode)
    episode_object.name = f"{show.name} {episode}"
    episode_object.status = status
    episode_object.airdate = airdate
    episode_object.save_to_db()
    return episode_object


class StartupBatchLoadTests(conftest.SickChillTestDBCase):
    def test_load_shows_from_db_uses_batched_rows(self):
        today = sc_today()
        first = _save_show(9401, "Batch Show A")
        second = _save_show(9402, "Batch Show B")
        _save_episode(first, 1, 1, WANTED, today + timedelta(days=2))
        _save_episode(second, 1, 1, UNAIRED, today + timedelta(days=9))
        db.DBConnection().action(
            "INSERT OR REPLACE INTO imdb_info (indexer_id, imdb_id, title, tmdb_id) VALUES (?, ?, ?, ?)",
            [first.indexerid, "tt9401", "Batch Show A", 55],
        )
        settings.show_list = []

        traced = []
        original_select = db.DBConnection.select

        def counting_select(self, query, args=None):
            traced.append(query)
            return original_select(self, query, args)

        db.DBConnection.select = counting_select
        try:
            SickChill.load_shows_from_db()
        finally:
            db.DBConnection.select = original_select

        loaded = {show.indexerid: show for show in settings.show_list}
        self.assertIn(9401, loaded)
        self.assertIn(9402, loaded)
        self.assertEqual(loaded[9401].name, "Batch Show A")
        self.assertEqual(loaded[9402].name, "Batch Show B")
        self.assertEqual(int(loaded[9401].imdb_info.get("tmdb_id") or 0), 55)
        self.assertEqual(loaded[9401].next_airdate, (today + timedelta(days=2)).toordinal())
        self.assertEqual(loaded[9402].next_airdate, (today + timedelta(days=9)).toordinal())

        show_queries = [query for query in traced if "FROM tv_shows" in query]
        imdb_queries = [query for query in traced if "FROM imdb_info" in query]
        next_queries = [query for query in traced if "MIN(airdate)" in query]
        self.assertEqual(len(show_queries), 1)
        self.assertEqual(len(imdb_queries), 1)
        self.assertEqual(len(next_queries), 1)
        self.assertFalse(any("WHERE indexer_id = ?" in query for query in show_queries))

    def test_direct_tvshow_construction_still_loads_from_db(self):
        saved = _save_show(9403, "Direct Show")
        settings.show_list = []

        loaded = TVShow(1, saved.indexerid, "en")

        self.assertEqual(loaded.name, "Direct Show")
        self.assertEqual(loaded.indexerid, 9403)
