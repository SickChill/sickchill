"""Episode rows need a season and an episode number: never create one without, skip and report existing ones."""

from unittest.mock import patch

from sickchill import db
from sickchill.common import WANTED, HD1080p
from sickchill.databases import main
from sickchill.tv import TVShow
from tests import conftest

SHOW_ID = 465214
SHOW_NAME = "Dusk Beyond the End of the World"
BAD_LOCATION = "/anime/Dusk Beyond the End of the World/Season 01/Dusk Beyond the End of the World - S01E -.mkv"


def _save_show():
    show = TVShow(1, SHOW_ID, "en")
    show.name = SHOW_NAME
    show.quality = HD1080p
    show.save_to_db()
    return show


def _save_episode(show, season, episode):
    episode_object = show.get_episode(season, episode)
    episode_object.name = f"Episode {episode}"
    episode_object.status = WANTED
    episode_object.save_to_db()
    return episode_object


def _insert_row_without_number(season=1, location=BAD_LOCATION):
    """Write the broken row the way it was found in a real database."""
    connection = db.DBConnection()
    connection.action(
        "INSERT INTO tv_episodes (showid, indexerid, indexer, name, season, episode, airdate, status, location) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [SHOW_ID, 0, "1", "", season, None, 1, 1604, location],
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
