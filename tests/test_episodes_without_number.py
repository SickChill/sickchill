"""Episode rows need a season and an episode number: never create one without, skip and report existing ones."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

from sickchill import db, settings
from sickchill.common import DOWNLOADED, SEASON_RESULT, SKIPPED, UNAIRED, WANTED, HD1080p, Overview, Quality
from sickchill.databases import main
from sickchill.helper.network_timezones import sc_today
from sickchill.process.failedProcessor import FailedProcessor
from sickchill.search.dailysearcher import DailySearcher
from sickchill.search.search import search_providers
from sickchill.show.ComingEpisodes import ComingEpisodes
from sickchill.show.subtitles import SubtitlesFinder
from sickchill.tv import TVEpisode, TVShow
from sickchill.views.api.webapi import CMDShowSeasonList, CMDShowSeasons
from sickchill.views.home import Home, _partition_formatted_episodes, display_show_episode_query, split_display_episode_batch
from sickchill.views.manage.index import Manage, collect_backlog_overview
from tests import conftest
from tests.test_search import _hydrate_episode_from_db_row, _provider

SHOW_ID = 465214
SHOW_NAME = "Dusk Beyond the End of the World"
BAD_LOCATION = "/anime/Dusk Beyond the End of the World/Season 01/Dusk Beyond the End of the World - S01E -.mkv"
GOOD_LOCATION = BAD_LOCATION.replace("S01E -", "S01E01")


def _save_show():
    show = TVShow(1, SHOW_ID, "en")
    show.name = SHOW_NAME
    show.quality = HD1080p
    show.save_to_db()
    return show


def _save_episode(show, season, episode, status=WANTED, location=None, airdate=None):
    episode_object = show.get_episode(season, episode)
    episode_object.name = f"Episode {episode}"
    episode_object.status = status
    episode_object.airdate = airdate or sc_today()
    if location:
        episode_object.location = location
    episode_object.save_to_db()
    return episode_object


def _insert_row_without_number(season=1, location=BAD_LOCATION, status=1604, airdate=1, episode=None, absolute_number=0):
    """Write the broken row the way it was found in a real database (by default)."""
    connection = db.DBConnection()
    connection.action(
        "INSERT INTO tv_episodes (showid, indexerid, indexer, name, season, episode, airdate, status, location, subtitles, "
        "subtitles_searchcount, subtitles_lastsearch, absolute_number) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [SHOW_ID, 0, "1", "", season, episode, airdate, status, location, "", 0, "0001-01-01 00:00:00", absolute_number],
    )
    return connection.select(
        "SELECT episode_id FROM tv_episodes WHERE showid = ? AND (season IS NULL OR episode IS NULL) ORDER BY episode_id DESC LIMIT 1", [SHOW_ID]
    )[0]["episode_id"]


def _rows_without_number():
    return db.DBConnection().select("SELECT episode_id FROM tv_episodes WHERE season IS NULL OR episode IS NULL")


class EpisodesWithoutNumberTestCase(conftest.SickChillTestDBCase):
    """The test database is shared by the whole run, so start and end without this show's rows."""

    @staticmethod
    def _clear():
        connection = db.DBConnection()
        connection.action("DELETE FROM tv_episodes WHERE showid = ? OR season IS NULL OR episode IS NULL", [SHOW_ID])
        connection.action("DELETE FROM tv_shows WHERE indexer_id = ?", [SHOW_ID])

    def setUp(self):
        super().setUp()
        self._clear()

    def tearDown(self):
        self._clear()
        super().tearDown()


class GetEpisodeWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def test_missing_episode_number_creates_nothing(self):
        show = _save_show()

        self.assertIsNone(show.get_episode(1, None))
        self.assertIsNone(show.get_episode(None, 1))
        self.assertEqual(_rows_without_number(), [])
        self.assertNotIn(None, show.episodes.get(1, {}))

    def test_valid_numbers_still_create_the_episode(self):
        show = _save_show()

        episode = show.get_episode(0, 3)

        self.assertIsNotNone(episode)
        self.assertEqual((episode.season, episode.episode), (0, 3))


class RowsWithoutNumberAreSkippedTests(EpisodesWithoutNumberTestCase):
    def test_episode_rows_skip_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number()

        rows = show.episode_rows_by_season_episode()

        self.assertEqual(list(rows), [(1, 1)])

    def test_get_all_episodes_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number()

        episodes = show.get_all_episodes()

        self.assertEqual([(episode.season, episode.episode) for episode in episodes], [(1, 1)])


class SanityCheckReportsRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def test_broken_row_is_reported_and_kept(self):
        _save_show()
        episode_id = _insert_row_without_number()

        with patch("sickchill.databases.main.logger") as log:
            main.MainSanityCheck(db.DBConnection()).check_episodes_without_number()

        warnings = [call.args[0] for call in log.warning.call_args_list]
        self.assertEqual(len(warnings), 1)
        self.assertIn(f"Episode row {episode_id}", warnings[0])
        self.assertIn(SHOW_NAME, warnings[0])
        self.assertIn(BAD_LOCATION, warnings[0])
        self.assertEqual([row["episode_id"] for row in _rows_without_number()], [episode_id])

    def test_clean_database_reports_nothing(self):
        show = _save_show()
        _save_episode(show, 1, 1)

        with patch("sickchill.databases.main.logger") as log:
            main.MainSanityCheck(db.DBConnection()).check_episodes_without_number()

        log.warning.assert_not_called()


class LoadersSkipRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def test_load_episodes_from_db_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number()

        self.assertEqual(show.load_episodes_from_db(), {1: {1: True}})

    def test_indexer_update_preload_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number()
        indexer = MagicMock()
        indexer.episodes.return_value = []

        with patch.object(TVShow, "idxr", new_callable=PropertyMock, return_value=indexer):
            show.load_episodes_from_indexer()

        indexer.episodes.assert_called_once_with(show)

    def test_refresh_dir_skips_the_broken_row(self):
        show = _save_show()
        show._location = conftest.SHOW_DIR
        episode_id = _insert_row_without_number()

        show.refresh_dir()

        self.assertEqual([row["episode_id"] for row in _rows_without_number()], [episode_id])


class SearchesSkipRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def test_season_pack_check_skips_the_broken_row(self):
        show = _save_show()
        show.quality = Quality.HDTV
        show.save_to_db()
        first = _save_episode(show, 1, 1)
        _insert_row_without_number(status=WANTED)
        settings.show_list = [show]
        show.flush_episodes()
        pack = SimpleNamespace(
            name="Dusk.Beyond.the.End.of.the.World.S01.720p.HDTV.x264-GROUP",
            quality=Quality.HDTV,
            episodes=[],
            show=show,
            url="http://pack",
            provider=SimpleNamespace(name="FakeProvider", provider_type="nzb"),
        )
        provider = _provider(search_mode="season", search_fallback=False)
        provider.find_search_results.return_value = {SEASON_RESULT: [pack]}

        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch.object(TVEpisode, "specify_episode", _hydrate_episode_from_db_row),
        ):
            found = search_providers(show, [first], manual=False)

        self.assertEqual([item.url for item in found], ["http://pack"])
        self.assertEqual([episode.episode for episode in found[0].episodes], [1])

    def test_daily_searcher_skips_the_broken_row_and_still_queues_the_search(self):
        show = _save_show()
        settings.show_list = [show]
        _insert_row_without_number(status=UNAIRED, airdate=sc_today().toordinal(), location="")

        with (
            patch("sickchill.search.dailysearcher.network_timezones.network_dict", {"network": 1}),
            patch("sickchill.search.dailysearcher.settings.searchQueueScheduler") as scheduler,
        ):
            DailySearcher()._prepare()

        scheduler.action.add_item.assert_called_once()


class SubtitleDownloadSkipsRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def test_download_all_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1, status=Quality.compositeStatus(DOWNLOADED, Quality.HDTV), location=BAD_LOCATION.replace("S01E -", "S01E01"))
        _insert_row_without_number()
        settings.show_list = [show]
        handler = MagicMock()
        handler.request.body_arguments = {f"{SHOW_ID}-all": [b"on"]}
        handler.get_body_argument.return_value = "on"

        with (
            patch("sickchill.views.manage.index.settings.SUBTITLES_INCLUDE_SPECIALS", False),
            patch.object(TVEpisode, "download_subtitles") as download,
        ):
            Manage.downloadSubtitleMissed(handler)

        download.assert_called_once_with()

    def test_subtitle_finder_skips_the_broken_row_without_an_error(self):
        show = _save_show()
        show.subtitles = 1
        show.save_to_db()
        _save_episode(show, 1, 1, status=Quality.compositeStatus(DOWNLOADED, Quality.HDTV), location=GOOD_LOCATION)
        _insert_row_without_number()
        settings.show_list = [show]

        with (
            patch("sickchill.show.subtitles.settings.USE_SUBTITLES", True),
            patch("sickchill.show.subtitles.settings.SUBTITLES_INCLUDE_SPECIALS", False),
            patch("sickchill.show.subtitles.enabled_service_list", return_value=["service"]),
            patch("sickchill.show.subtitles.wanted_languages", side_effect=lambda sql_like=None: "%eng%" if sql_like else ["eng"]),
            patch("sickchill.show.subtitles.needs_subtitles", return_value=True),
            patch("sickchill.show.subtitles.os.path.isfile", return_value=True),
            patch("sickchill.show.subtitles.logger") as log,
            patch.object(TVEpisode, "download_subtitles", return_value=[]) as download,
        ):
            SubtitlesFinder().run(force=True)

        download.assert_called_once_with()
        log.error.assert_not_called()


class StatusAndRenameSkipRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def test_set_status_skips_the_broken_row_and_saves_the_rest(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number(status=WANTED)
        settings.show_list = [show]
        handler = MagicMock()
        handler.to_change_show = str(SHOW_ID)
        handler.to_change_eps = ["1x1", "1xNone"]
        handler.get_body_argument.return_value = str(SKIPPED)

        with patch("sickchill.views.home.settings.USE_TRAKT", False):
            Home.setStatus(handler, direct=True)

        handler._genericMessage.assert_not_called()
        saved = db.DBConnection().select("SELECT status FROM tv_episodes WHERE showid = ? AND season = 1 AND episode = 1", [SHOW_ID])
        self.assertEqual(int(saved[0]["status"]), SKIPPED)

    def test_manage_change_all_statuses_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number(status=WANTED)
        settings.show_list = [show]
        handler = MagicMock()
        handler.request.body_arguments = {f"{SHOW_ID}-all": [b"on"]}
        handler.get_body_argument.side_effect = lambda name, default=None: {"oldStatus": str(WANTED), "newStatus": str(SKIPPED)}.get(name, "on")

        Manage.changeEpisodeStatuses(handler)

        self.assertEqual(handler.to_change_eps, ["1x1"])

    def test_rename_ignores_a_related_row_without_a_season(self):
        show = _save_show()
        show._location = conftest.SHOW_DIR
        _save_episode(show, 1, 1, location=GOOD_LOCATION)
        _insert_row_without_number(season=None, episode=2, location=GOOD_LOCATION)
        settings.show_list = [show]
        handler = MagicMock()
        handler.get_body_argument.side_effect = lambda name, default=None: {"show": str(SHOW_ID), "eps": "1x1"}.get(name, default)

        with patch.object(TVEpisode, "rename", autospec=True) as rename:
            Home.doRename(handler)

        rename.assert_called_once()
        self.assertEqual(rename.call_args.args[0].related_episodes, [])


class PagesSkipRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def _show_with_broken_row(self, **row):
        show = _save_show()
        _save_episode(show, 1, 1, status=Quality.compositeStatus(DOWNLOADED, Quality.HDTV), location=GOOD_LOCATION)
        _save_episode(show, 1, 2, status=Quality.compositeStatus(DOWNLOADED, Quality.HDTV), location=GOOD_LOCATION.replace("E01", "E02"))
        _insert_row_without_number(**row)
        settings.show_list = [show]
        return show

    def test_show_page_query_and_batch_loader_skip_the_broken_row(self):
        show = self._show_with_broken_row()

        rows = display_show_episode_query(show)

        self.assertEqual([(row["season"], row["episode"]) for row in rows], [(1, 2), (1, 1)])
        continued, fresh = _partition_formatted_episodes(rows, rows[:1])
        self.assertEqual(len(continued) + len(fresh), 2)

    def test_later_show_page_batch_after_the_last_episode_is_empty(self):
        show = self._show_with_broken_row()
        rows = display_show_episode_query(show)

        # A later batch request (displayShowEpisodes) resumes after the last episode the client rendered.
        # NULL sorts last in "episode DESC", so without the filter the broken row is this batch's window.
        continued, fresh, consumed = split_display_episode_batch(rows, 2, 100, continue_season="1", after=(1, 1))

        self.assertEqual((continued, fresh, consumed), ([], [], 0))

    def test_manage_missed_subtitles_list_skips_the_broken_row(self):
        self._show_with_broken_row()

        with patch("sickchill.views.manage.index.settings.SUBTITLES_INCLUDE_SPECIALS", False):
            result = json.loads(Manage.showSubtitleMissed(SHOW_ID, "eng"))

        self.assertEqual(sorted(result["1"]), ["1", "2"])

    def test_manage_episode_status_list_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number(status=WANTED)

        result = json.loads(Manage.showEpisodeStatuses(SHOW_ID, str(WANTED)))

        self.assertEqual(list(result["1"]), ["1"])

    def test_api_seasons_skip_the_broken_rows(self):
        self._show_with_broken_row()
        _insert_row_without_number(season=None, episode=5)
        # Season 2 has only a row without an episode number, so no command may report it.
        _insert_row_without_number(season=2)

        all_seasons = CMDShowSeasons((), {"indexerid": str(SHOW_ID)}).run()
        one_season = CMDShowSeasons((), {"indexerid": str(SHOW_ID), "season": "1"}).run()
        season_list = CMDShowSeasonList((), {"indexerid": str(SHOW_ID)}).run()

        self.assertEqual(sorted(all_seasons["data"][1]), [1, 2])
        self.assertEqual(sorted(one_season["data"]), [1, 2])
        self.assertEqual(season_list["data"], [1])

    def test_schedule_skips_the_broken_row(self):
        show = _save_show()
        show.network = "Network"
        show.airs = "Monday 8:00 PM"
        show.save_to_db()
        _save_episode(show, 1, 1)
        _insert_row_without_number(status=WANTED, airdate=sc_today().toordinal(), location="")
        settings.show_list = [show]

        with patch("sickchill.show.ComingEpisodes.settings.COMING_EPS_MISSED_RANGE", 7):
            rows = ComingEpisodes.get_coming_episodes(ComingEpisodes.categories, "date", False)

        self.assertEqual([(row["season"], row["episode"]) for row in rows], [(1, 1)])

    def test_schedule_window_ignores_a_broken_row_airing_today(self):
        show = _save_show()
        show.network = "Network"
        show.airs = "Monday 8:00 PM"
        show.save_to_db()
        _save_episode(show, 1, 1, status=UNAIRED, airdate=sc_today() + timedelta(days=20))
        _insert_row_without_number(status=WANTED, airdate=sc_today().toordinal(), location="")
        settings.show_list = [show]

        with patch("sickchill.show.ComingEpisodes.settings.COMING_EPS_MISSED_RANGE", 7):
            rows = ComingEpisodes.get_coming_episodes(ComingEpisodes.categories, "date", False)

        self.assertEqual([(row["season"], row["episode"]) for row in rows], [(1, 1)])


class ManageCountsSkipRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    """Each page's count must match the episode list it expands to, which already skips the broken row."""

    @staticmethod
    def _render_kwargs(page, **query):
        handler = MagicMock()
        handler.get_query_argument.side_effect = lambda name, default=None: query.get(name, default)
        with patch("sickchill.views.manage.index.PageTemplate") as template:
            page(handler)
        return template.return_value.render.call_args.kwargs

    def test_episode_overview_count_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number(status=WANTED)

        rendered = self._render_kwargs(Manage.episodeStatuses, whichStatus=str(WANTED))

        # The count covers every show in the shared test database; only this show's count matters.
        self.assertEqual(rendered["ep_counts"].get(SHOW_ID), 1)

    def test_missed_subtitles_count_skips_the_broken_row(self):
        show = _save_show()
        show.subtitles = 1
        show.save_to_db()
        _save_episode(show, 1, 1, status=Quality.compositeStatus(DOWNLOADED, Quality.HDTV), location=GOOD_LOCATION)
        _insert_row_without_number()

        rendered = self._render_kwargs(Manage.subtitleMissed, whichSubs="eng")

        self.assertEqual(rendered["ep_counts"].get(SHOW_ID), 1)

    def test_backlog_overview_count_skips_the_broken_row(self):
        show = _save_show()
        _save_episode(show, 1, 1)
        _insert_row_without_number(status=WANTED)

        overview = collect_backlog_overview([show], db.DBConnection())

        self.assertEqual(overview["show_counts"][SHOW_ID][Overview.WANTED], 1)
        self.assertEqual(list(overview["show_categories"][SHOW_ID]), ["S01E01"])
        self.assertEqual(overview["total_wanted"], 1)


class FailedProcessorSkipsMissingEpisodeTests(EpisodesWithoutNumberTestCase):
    RELEASE = "Dusk.Beyond.the.End.of.the.World.E01.1080p.WEB-GROUP"

    def _process(self, show, season, episodes):
        parsed = SimpleNamespace(
            show=show, series_name=SHOW_NAME, season_number=season, episode_numbers=episodes, extra_info="", release_group="GROUP", air_date=None
        )
        with (
            patch("sickchill.process.failedProcessor.show_name_helpers.determine_release_name", return_value=self.RELEASE),
            patch("sickchill.process.failedProcessor.NameParser") as parser,
            patch("sickchill.process.failedProcessor.settings.searchQueueScheduler") as scheduler,
            patch("sickchill.process.failedProcessor.logger") as log,
        ):
            parser.return_value.parse.return_value = parsed
            processor = FailedProcessor("/downloads/failed", self.RELEASE)
            result = processor.process()
        return result, scheduler.action.add_item, log, processor

    def test_release_without_a_season_queues_nothing_and_warns(self):
        show = _save_show()

        result, add_item, log, processor = self._process(show, None, [1])

        self.assertTrue(result)
        add_item.assert_not_called()
        warnings = [call.args[1] for call in log.log.call_args_list if call.args[0] == log.WARNING]
        self.assertEqual(len(warnings), 1)
        self.assertIn(SHOW_NAME, warnings[0])
        self.assertIn("no season number", processor.log)

    def test_found_episode_is_still_queued(self):
        show = _save_show()
        episode = _save_episode(show, 1, 1)

        result, add_item, _log, _processor = self._process(show, 1, [1])

        self.assertTrue(result)
        add_item.assert_called_once()
        self.assertEqual([item.episode for item in add_item.call_args.args[0].segment], [episode.episode])


class AbsoluteNumberLookupSkipsRowsWithoutNumberTests(EpisodesWithoutNumberTestCase):
    def test_absolute_number_finds_the_valid_episode(self):
        show = _save_show()
        show.anime = 1
        show.save_to_db()
        episode = show.get_episode(1, 1)
        episode.absolute_number = 1
        episode.save_to_db()
        _insert_row_without_number(absolute_number=1)
        show.flush_episodes()

        found = show.get_episode(absolute_number=1)

        self.assertIsNotNone(found)
        self.assertEqual((found.season, found.episode), (1, 1))
