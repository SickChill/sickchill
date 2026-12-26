"""Episode DB loads trust recorded file sizes, reuse scene-numbering rows, and group shared locations."""

import os
import tempfile
import threading
from unittest.mock import patch

from sickchill import db, settings
from sickchill.show import scene_numbering
from sickchill.tv import TVEpisode, TVShow
from tests import conftest


class EpisodeLoadHydrationTests(conftest.SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        scene_numbering.invalidate_scene_numbering_cache()
        self.show = TVShow(1, 9501, "en")
        self.show.name = "Hydration Show"
        self.show.scene = 1
        self.show.save_to_db()
        settings.show_list = [self.show]

    def tearDown(self):
        scene_numbering.invalidate_scene_numbering_cache()
        super().tearDown()

    def test_load_from_db_trusts_recorded_file_size_when_location_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            location = os.path.join(tmp, "episode.mkv")
            with open(location, "wb") as handle:
                handle.write(b"abc")

            episode = TVEpisode(self.show, 1, 1)
            episode.name = "Sized"
            episode.location = location
            episode.save_to_db()
            db.DBConnection().action(
                "UPDATE tv_episodes SET location = ?, file_size = ? WHERE showid = ? AND season = ? AND episode = ?",
                [location, 999, self.show.indexerid, 1, 1],
            )

            loaded = TVEpisode(self.show, 1, 1)
            with patch("sickchill.tv.os.path.getsize") as getsize, patch("sickchill.tv.os.path.isfile", return_value=True):
                self.assertTrue(loaded.load_from_db(1, 1))

            getsize.assert_not_called()
            self.assertEqual(loaded.file_size, 999)
            self.assertEqual(os.path.normpath(loaded.location), os.path.normpath(location))

    def test_load_from_db_stats_when_file_size_is_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            location = os.path.join(tmp, "episode.mkv")
            with open(location, "wb") as handle:
                handle.write(b"abcd")

            episode = TVEpisode(self.show, 1, 2)
            episode.name = "Unsized"
            episode.save_to_db()
            db.DBConnection().action(
                "UPDATE tv_episodes SET location = ?, file_size = ? WHERE showid = ? AND season = ? AND episode = ?",
                [location, 0, self.show.indexerid, 1, 2],
            )

            loaded = TVEpisode(self.show, 1, 2)
            self.assertTrue(loaded.load_from_db(1, 2))
            self.assertEqual(loaded.file_size, 4)

    def test_scene_numbering_rows_are_loaded_once_per_show(self):
        db.DBConnection().action(
            "INSERT OR REPLACE INTO scene_numbering (indexer, indexer_id, season, episode, scene_season, scene_episode, absolute_number, scene_absolute_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [1, self.show.indexerid, 1, 1, 2, 3, 1, 8],
        )
        scene_numbering.invalidate_scene_numbering_cache(self.show.indexerid, self.show.indexer)

        traced = []
        original_select = db.DBConnection.try_select

        def counting_select(self, query, args=None):
            traced.append(query)
            return original_select(self, query, args)

        db.DBConnection.try_select = counting_select
        try:
            first = scene_numbering.find_scene_numbering(self.show.indexerid, self.show.indexer, 1, 1)
            second = scene_numbering.find_scene_numbering(self.show.indexerid, self.show.indexer, 1, 1)
            absolute = scene_numbering.find_scene_absolute_numbering(self.show.indexerid, self.show.indexer, 1)
        finally:
            db.DBConnection.try_select = original_select

        self.assertEqual(first, (2, 3))
        self.assertEqual(second, (2, 3))
        self.assertEqual(absolute, 8)
        scene_queries = [query for query in traced if "FROM scene_numbering" in query]
        self.assertEqual(len(scene_queries), 1)

    def test_scene_numbering_update_invalidates_the_show_cache(self):
        scene_numbering.set_scene_numbering(self.show.indexerid, self.show.indexer, season=1, episode=4, sceneSeason=5, sceneEpisode=6)
        self.assertEqual(scene_numbering.find_scene_numbering(self.show.indexerid, self.show.indexer, 1, 4), (5, 6))

        scene_numbering.set_scene_numbering(self.show.indexerid, self.show.indexer, season=1, episode=4, sceneSeason=7, sceneEpisode=8)
        self.assertEqual(scene_numbering.find_scene_numbering(self.show.indexerid, self.show.indexer, 1, 4), (7, 8))

    def test_scene_numbering_cache_does_not_keep_rows_fetched_before_invalidation(self):
        db.DBConnection().action(
            "INSERT OR REPLACE INTO scene_numbering (indexer, indexer_id, season, episode, scene_season, scene_episode, absolute_number, scene_absolute_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [1, self.show.indexerid, 1, 5, 1, 5, 5, 5],
        )
        scene_numbering.invalidate_scene_numbering_cache(self.show.indexerid, self.show.indexer)

        started = threading.Event()
        release = threading.Event()
        original_select = db.DBConnection.try_select

        def blocking_select(self, query, args=None):
            rows = original_select(self, query, args)
            if "FROM scene_numbering" in query:
                started.set()
                release.wait(2)
            return rows

        db.DBConnection.try_select = blocking_select
        try:
            worker = threading.Thread(target=scene_numbering.find_scene_numbering, args=(self.show.indexerid, self.show.indexer, 1, 5))
            worker.start()
            self.assertTrue(started.wait(2))
            db.DBConnection().action(
                "UPDATE scene_numbering SET scene_season = ?, scene_episode = ? WHERE indexer = ? AND indexer_id = ? AND season = ? AND episode = ?",
                [2, 9, 1, self.show.indexerid, 1, 5],
            )
            invalidator = threading.Thread(target=scene_numbering.invalidate_scene_numbering_cache, args=(self.show.indexerid, self.show.indexer))
            invalidator.start()
            release.set()
            worker.join(2)
            invalidator.join(2)
        finally:
            db.DBConnection.try_select = original_select
            release.set()

        self.assertEqual(scene_numbering.find_scene_numbering(self.show.indexerid, self.show.indexer, 1, 5), (2, 9))

    def test_scene_numbering_cache_does_not_keep_a_failed_read(self):
        db.DBConnection().action(
            "INSERT OR REPLACE INTO scene_numbering (indexer, indexer_id, season, episode, scene_season, scene_episode, absolute_number, scene_absolute_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [1, self.show.indexerid, 1, 6, 3, 4, 6, 6],
        )
        scene_numbering.invalidate_scene_numbering_cache(self.show.indexerid, self.show.indexer)

        original_select = db.DBConnection.try_select
        failed = {"done": False}

        def fail_once(self, query, args=None):
            if "FROM scene_numbering" in query and not failed["done"]:
                failed["done"] = True
                return None
            return original_select(self, query, args)

        db.DBConnection.try_select = fail_once
        try:
            self.assertIsNone(scene_numbering.find_scene_numbering(self.show.indexerid, self.show.indexer, 1, 6))
            self.assertEqual(scene_numbering.find_scene_numbering(self.show.indexerid, self.show.indexer, 1, 6), (3, 4))
        finally:
            db.DBConnection.try_select = original_select


class GetAllEpisodesTests(conftest.SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        self.show = TVShow(1, 9701, "en")
        self.show.name = "Multi Episode Show"
        self.show.save_to_db()

        first = self.show.get_episode(1, 1)
        first.name = "Part One"
        first.location = r"C:\media\multi.mkv"
        first.save_to_db()

        second = self.show.get_episode(1, 2)
        second.name = "Part Two"
        second.location = r"C:\media\multi.mkv"
        second.save_to_db()

        third = self.show.get_episode(1, 3)
        third.name = "Single"
        third.location = r"C:\media\single.mkv"
        third.save_to_db()
        # Tests stub specify_episode, so keep the cached objects that already have locations.
        for episode in (first, second, third):
            episode.load_from_db(episode.season, episode.episode)

    def test_related_episodes_are_grouped_from_one_location_query(self):
        traced = []
        original_select = db.DBConnection.select

        def counting_select(self, query, args=None):
            traced.append(query)
            return original_select(self, query, args)

        db.DBConnection.select = counting_select
        try:
            episodes = self.show.get_all_episodes()
        finally:
            db.DBConnection.select = original_select

        by_number = {(episode.season, episode.episode): episode for episode in episodes}
        self.assertEqual(sorted(by_number), [(1, 1), (1, 2), (1, 3)])
        self.assertEqual([episode.episode for episode in by_number[(1, 1)].related_episodes], [2])
        self.assertEqual([episode.episode for episode in by_number[(1, 2)].related_episodes], [1])
        self.assertEqual(by_number[(1, 3)].related_episodes, [])
        self.assertFalse(any("COUNT" in query.upper() for query in traced))
        self.assertEqual(sum(1 for query in traced if "FROM tv_episodes WHERE showid" in query), 1)
        self.assertEqual(sum(1 for query in traced if "FROM tv_episodes JOIN tv_shows" in query), 1)
