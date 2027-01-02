"""Episode rows need a season and an episode number: never create one without, skip and report existing ones."""

from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

from sickchill import db, settings
from sickchill.common import DOWNLOADED, SEASON_RESULT, UNAIRED, WANTED, HD1080p, Quality
from sickchill.databases import main
from sickchill.helper.network_timezones import sc_today
from sickchill.search.dailysearcher import DailySearcher
from sickchill.search.search import search_providers
from sickchill.tv import TVEpisode, TVShow
from sickchill.views.manage.index import Manage
from tests import conftest
from tests.test_search import _hydrate_episode_from_db_row, _provider

SHOW_ID = 465214
SHOW_NAME = "Dusk Beyond the End of the World"
BAD_LOCATION = "/anime/Dusk Beyond the End of the World/Season 01/Dusk Beyond the End of the World - S01E -.mkv"


def _save_show():
    show = TVShow(1, SHOW_ID, "en")
    show.name = SHOW_NAME
    show.quality = HD1080p
    show.save_to_db()
    return show


def _save_episode(show, season, episode, status=WANTED, location=None):
    episode_object = show.get_episode(season, episode)
    episode_object.name = f"Episode {episode}"
    episode_object.status = status
    episode_object.airdate = sc_today()
    if location:
        episode_object.location = location
    episode_object.save_to_db()
    return episode_object


def _insert_row_without_number(season=1, location=BAD_LOCATION, status=1604, airdate=1):
    """Write the broken row the way it was found in a real database (by default)."""
    connection = db.DBConnection()
    connection.action(
        "INSERT INTO tv_episodes (showid, indexerid, indexer, name, season, episode, airdate, status, location) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [SHOW_ID, 0, "1", "", season, None, airdate, status, location],
    )
    return connection.select("SELECT episode_id FROM tv_episodes WHERE showid = ? AND episode IS NULL", [SHOW_ID])[0]["episode_id"]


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
