"""Backlog overview collection and quality lookback search limits."""

import datetime

from dateutil.relativedelta import relativedelta

from sickchill import db, settings
from sickchill.common import DOWNLOADED, SNATCHED, WANTED, HD1080p, Overview, Quality
from sickchill.helper.network_timezones import sc_today
from sickchill.search.searchBacklog import BacklogSearcher, normalize_quality_backlog_unit, quality_airdate_allowed, quality_backlog_cutoff
from sickchill.tv import TVShow
from sickchill.views.api.webapi import CMDBacklog
from sickchill.views.manage.index import collect_backlog_overview
from tests import conftest


def _save_show(indexer_id, name, paused=False):
    show = TVShow(1, indexer_id, "en")
    show.name = name
    show.quality = HD1080p
    show.paused = paused
    show.save_to_db()
    return show


def _save_episode(show, season, episode, name, status, airdate=None):
    episode_object = show.get_episode(season, episode)
    episode_object.name = name
    episode_object.status = status
    if airdate is not None:
        episode_object.airdate = airdate
    episode_object.save_to_db()
    return episode_object


class BacklogOverviewCollectTests(conftest.SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        self._old_amount = settings.BACKLOG_QUALITY_SEARCH
        self._old_unit = settings.BACKLOG_QUALITY_SEARCH_UNIT
        self._old_missing_only = settings.BACKLOG_MISSING_ONLY
        settings.BACKLOG_QUALITY_SEARCH = 0
        settings.BACKLOG_QUALITY_SEARCH_UNIT = "days"
        settings.BACKLOG_MISSING_ONLY = False

    def tearDown(self):
        settings.BACKLOG_QUALITY_SEARCH = self._old_amount
        settings.BACKLOG_QUALITY_SEARCH_UNIT = self._old_unit
        settings.BACKLOG_MISSING_ONLY = self._old_missing_only
        super().tearDown()

    def test_collects_unpaused_wanted_and_quality_episodes(self):
        show = _save_show(8101, "Active Show")
        _save_episode(show, 1, 1, "Wanted Ep", WANTED)
        _save_episode(show, 1, 2, "Low Quality", Quality.compositeStatus(DOWNLOADED, Quality.SDTV))

        overview = collect_backlog_overview([show], db.DBConnection())
        counts = overview["show_counts"][show.indexerid]

        self.assertEqual([item.indexerid for item in overview["backlog_shows"]], [show.indexerid])
        self.assertEqual(counts[Overview.WANTED], 1)
        self.assertEqual(counts[Overview.QUAL], 1)
        self.assertEqual(overview["total_wanted"], 1)
        self.assertEqual(overview["total_qual"], 1)

    def test_includes_paused_wanted_and_quality_without_counting_them_in_totals(self):
        paused = _save_show(8102, "Paused Show", paused=True)
        _save_episode(paused, 1, 1, "Paused Wanted", WANTED)
        _save_episode(paused, 1, 2, "Paused Quality", Quality.compositeStatus(DOWNLOADED, Quality.SDTV))

        overview = collect_backlog_overview([paused], db.DBConnection())
        counts = overview["show_counts"][paused.indexerid]

        self.assertEqual([item.indexerid for item in overview["backlog_shows"]], [paused.indexerid])
        self.assertEqual(counts[Overview.WANTED], 1)
        self.assertEqual(counts[Overview.QUAL], 1)
        self.assertEqual(overview["total_wanted"], 0)
        self.assertEqual(overview["total_qual"], 0)

    def test_omits_paused_show_with_no_wanted_or_quality_episodes(self):
        paused = _save_show(8103, "Paused Complete", paused=True)
        _save_episode(paused, 1, 1, "Good Ep", Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV))

        overview = collect_backlog_overview([paused], db.DBConnection())

        self.assertEqual(overview["backlog_shows"], [])
        self.assertEqual(overview["show_counts"][paused.indexerid][Overview.GOOD], 1)

    def test_quality_lookback_hides_old_quality_rows_and_keeps_old_wanted(self):
        today = sc_today()
        settings.BACKLOG_QUALITY_SEARCH = 30
        settings.BACKLOG_QUALITY_SEARCH_UNIT = "days"
        show = _save_show(8104, "Lookback Show")
        _save_episode(show, 1, 1, "Old Wanted", WANTED, today - datetime.timedelta(days=90))
        _save_episode(show, 1, 2, "Old Quality", Quality.compositeStatus(DOWNLOADED, Quality.SDTV), today - datetime.timedelta(days=90))
        _save_episode(show, 1, 3, "Recent Quality", Quality.compositeStatus(DOWNLOADED, Quality.SDTV), today - datetime.timedelta(days=10))

        overview = collect_backlog_overview([show], db.DBConnection())
        counts = overview["show_counts"][show.indexerid]
        categories = overview["show_categories"][show.indexerid]

        self.assertEqual(counts[Overview.WANTED], 1)
        self.assertEqual(counts[Overview.QUAL], 1)
        self.assertEqual(categories["S01E01"], Overview.WANTED)
        self.assertNotIn("S01E02", categories)
        self.assertEqual(categories["S01E03"], Overview.QUAL)

    def test_collects_multiple_shows_from_one_batched_query(self):
        first = _save_show(8105, "First Show")
        second = _save_show(8106, "Second Show")
        _save_episode(first, 1, 2, "First Wanted", WANTED)
        _save_episode(first, 1, 1, "First Later", WANTED)
        _save_episode(second, 2, 1, "Second Wanted", WANTED)

        connection = db.DBConnection()
        traced = []
        original_select = connection.select

        def counting_select(query, args=None):
            traced.append(query)
            return original_select(query, args)

        connection.select = counting_select
        overview = collect_backlog_overview([first, second], connection)

        episode_queries = [query for query in traced if "FROM tv_episodes" in query]
        self.assertEqual(len(episode_queries), 1)
        self.assertEqual(overview["show_counts"][first.indexerid][Overview.WANTED], 2)
        self.assertEqual(overview["show_counts"][second.indexerid][Overview.WANTED], 1)
        self.assertEqual([row["episode"] for row in overview["show_sql_results"][first.indexerid]], [2, 1])

    def test_batched_query_chunks_when_show_count_exceeds_bind_limit(self):
        shows = []
        for index in range(3):
            show = _save_show(8110 + index, f"Chunk Show {index}")
            _save_episode(show, 1, 1, "Wanted Ep", WANTED)
            shows.append(show)

        connection = db.DBConnection()
        traced = []
        original_select = connection.select

        def counting_select(query, args=None):
            traced.append((query, args))
            return original_select(query, args)

        connection.select = counting_select
        original_chunk = db.SQLITE_BIND_CHUNK
        db.SQLITE_BIND_CHUNK = 2
        try:
            overview = collect_backlog_overview(shows, connection)
        finally:
            db.SQLITE_BIND_CHUNK = original_chunk

        episode_queries = [query for query, _args in traced if "FROM tv_episodes" in query]
        self.assertEqual(len(episode_queries), 2)

        self.assertEqual(sum(overview["show_counts"][show.indexerid][Overview.WANTED] for show in shows), 3)

    def test_missing_only_still_lists_downloaded_allowed_quality_as_qual(self):
        settings.BACKLOG_MISSING_ONLY = True
        show = _save_show(8107, "Missing Only Show")
        show.quality = Quality.combineQualities([Quality.HDTV], [Quality.FULLHDTV])
        show.save_to_db()
        allowed_status = Quality.compositeStatus(DOWNLOADED, Quality.HDTV)
        _save_episode(show, 1, 1, "Allowed Quality", allowed_status)
        _save_episode(show, 1, 2, "Preferred Quality", Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV))

        overview = collect_backlog_overview([show], db.DBConnection())
        counts = overview["show_counts"][show.indexerid]
        categories = overview["show_categories"][show.indexerid]

        self.assertEqual(show.get_overview(allowed_status), Overview.QUAL)
        self.assertEqual(show.get_overview(allowed_status, backlog=True), Overview.GOOD)
        self.assertEqual(counts[Overview.QUAL], 1)
        self.assertEqual(categories["S01E01"], Overview.QUAL)
        self.assertEqual(categories["S01E02"], Overview.GOOD)
        self.assertEqual(overview["total_qual"], 1)
        self.assertEqual([item.indexerid for item in overview["backlog_shows"]], [show.indexerid])


class ApiBacklogBatchTests(conftest.SickChillTestDBCase):
    def test_cmd_backlog_groups_wanted_episodes_and_skips_paused_shows(self):
        active = _save_show(8301, "API Active")
        paused = _save_show(8302, "API Paused", paused=True)
        _save_episode(active, 1, 2, "Wanted Two", WANTED)
        _save_episode(active, 1, 1, "Wanted One", WANTED)
        _save_episode(paused, 1, 1, "Paused Wanted", WANTED)
        settings.show_list = [active, paused]

        payload = CMDBacklog([], {}).run()
        data = payload["data"]

        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["indexerid"], active.indexerid)
        self.assertEqual([episode["episode"] for episode in data[0]["episodes"]], [2, 1])
        self.assertEqual(data[0]["episodes"][0]["paused"], 0)


class QualityBacklogLookbackTests(conftest.SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        self._old_amount = settings.BACKLOG_QUALITY_SEARCH
        self._old_unit = settings.BACKLOG_QUALITY_SEARCH_UNIT
        self._old_missing_only = settings.BACKLOG_MISSING_ONLY
        settings.BACKLOG_QUALITY_SEARCH = 1
        settings.BACKLOG_QUALITY_SEARCH_UNIT = "years"
        settings.BACKLOG_MISSING_ONLY = False

    def tearDown(self):
        settings.BACKLOG_QUALITY_SEARCH = self._old_amount
        settings.BACKLOG_QUALITY_SEARCH_UNIT = self._old_unit
        settings.BACKLOG_MISSING_ONLY = self._old_missing_only
        super().tearDown()

    def test_default_quality_lookback_is_one_year(self):
        self.assertEqual(settings.BACKLOG_QUALITY_SEARCH, 1)
        self.assertEqual(settings.BACKLOG_QUALITY_SEARCH_UNIT, "years")

    def test_zero_keeps_quality_lookback_unlimited(self):
        settings.BACKLOG_QUALITY_SEARCH = 0
        self.assertIsNone(quality_backlog_cutoff(today=datetime.date(2026, 12, 23)))
        self.assertTrue(quality_airdate_allowed(datetime.date(2000, 1, 1).toordinal(), today=datetime.date(2026, 12, 23)))

    def test_cutoff_uses_days_months_and_years(self):
        today = datetime.date(2026, 12, 23)
        settings.BACKLOG_QUALITY_SEARCH = 30
        settings.BACKLOG_QUALITY_SEARCH_UNIT = "days"
        self.assertEqual(quality_backlog_cutoff(today=today), datetime.date(2026, 11, 23))

        settings.BACKLOG_QUALITY_SEARCH = 2
        settings.BACKLOG_QUALITY_SEARCH_UNIT = "months"
        self.assertEqual(quality_backlog_cutoff(today=today), today - relativedelta(months=2))

        settings.BACKLOG_QUALITY_SEARCH = 1
        settings.BACKLOG_QUALITY_SEARCH_UNIT = "years"
        self.assertEqual(quality_backlog_cutoff(today=today), datetime.date(2025, 12, 23))

    def test_unknown_unit_falls_back_to_days(self):
        self.assertEqual(normalize_quality_backlog_unit("Months"), "months")
        self.assertEqual(normalize_quality_backlog_unit("weeks"), "days")
        self.assertEqual(normalize_quality_backlog_unit(""), "days")

    def test_quality_search_skips_episodes_older_than_the_lookback(self):
        today = sc_today()
        settings.BACKLOG_QUALITY_SEARCH = 30
        settings.BACKLOG_QUALITY_SEARCH_UNIT = "days"
        show = _save_show(8201, "Quality Lookback")
        _save_episode(show, 1, 1, "Old Wanted", WANTED, today - datetime.timedelta(days=90))
        _save_episode(show, 1, 2, "Old Quality", Quality.compositeStatus(DOWNLOADED, Quality.SDTV), today - datetime.timedelta(days=90))
        _save_episode(show, 1, 3, "Recent Quality", Quality.compositeStatus(DOWNLOADED, Quality.SDTV), today - datetime.timedelta(days=10))
        _save_episode(show, 1, 4, "Cutoff Quality", Quality.compositeStatus(DOWNLOADED, Quality.SDTV), today - datetime.timedelta(days=30))
        _save_episode(show, 1, 5, "Old Snatched", Quality.compositeStatus(SNATCHED, Quality.SDTV), today - datetime.timedelta(days=90))

        segments = BacklogSearcher._get_segments(show, datetime.date.min)
        episodes = sorted((episode.season, episode.episode) for season in segments.values() for episode in season)

        self.assertEqual(episodes, [(1, 1), (1, 3), (1, 4)])

    def test_missing_only_skips_downloaded_quality_episodes(self):
        settings.BACKLOG_MISSING_ONLY = True
        today = sc_today()
        show = _save_show(8202, "Missing Only Search")
        show.quality = Quality.combineQualities([Quality.HDTV], [Quality.FULLHDTV])
        show.save_to_db()
        _save_episode(show, 1, 1, "Wanted Ep", WANTED, today - datetime.timedelta(days=2))
        _save_episode(show, 1, 2, "Allowed Quality", Quality.compositeStatus(DOWNLOADED, Quality.HDTV), today - datetime.timedelta(days=2))

        segments = BacklogSearcher._get_segments(show, datetime.date.min)
        episodes = sorted((episode.season, episode.episode) for season in segments.values() for episode in season)

        self.assertEqual(episodes, [(1, 1)])
