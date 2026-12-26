"""
Test the SC API
"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sickchill import settings
from sickchill.tv import TVShow
from sickchill.views.index import WebRoot
from tests import conftest


def _save_show(indexer_id, name):
    show = TVShow(1, indexer_id, "en")
    show.name = name
    show.save_to_db()
    return show


def _save_episode(show, season, episode):
    episode_object = show.get_episode(season, episode)
    episode_object.name = f"S{season:02}E{episode:02}"
    episode_object.save_to_db()
    return episode_object


class ApiBuilderEpisodeLoadTests(conftest.SickChillTestDBCase):
    def _handler(self):
        handler = WebRoot.__new__(WebRoot)
        handler.request = SimpleNamespace(arguments={})
        handler.get_query_argument = lambda name, default=None: default
        handler.set_header = lambda *args, **kwargs: None
        return handler

    def test_apibuilder_page_does_not_embed_the_episode_table(self):
        captured = {}

        class FakeTemplate:
            def __init__(self, *args, **kwargs):
                pass

            def render(self, **kwargs):
                captured.update(kwargs)
                return "ok"

        handler = self._handler()
        saved_key = settings.API_KEY
        settings.API_KEY = "a" * 32
        try:
            with patch("sickchill.views.index.PageTemplate", FakeTemplate), patch("sickchill.views.index.db.DBConnection") as db_cls:
                self.assertEqual(handler.apibuilder(), "ok")
        finally:
            settings.API_KEY = saved_key

        db_cls.assert_not_called()
        self.assertEqual(captured["episodes"], {})

    def test_apibuilder_episodes_returns_only_the_selected_show(self):
        first = _save_show(9801, "Builder Show A")
        second = _save_show(9802, "Builder Show B")
        _save_episode(first, 1, 1)
        _save_episode(first, 1, 2)
        _save_episode(first, 0, 1)
        _save_episode(second, 2, 1)

        handler = self._handler()
        payload = json.loads(handler.apibuilder_episodes(first.indexerid))

        self.assertEqual(payload["0"], [1])
        self.assertEqual(payload["1"], [1, 2])
        self.assertNotIn("2", payload)

    def test_apibuilder_episodes_reports_a_failed_read(self):
        show = _save_show(9803, "Builder Show C")
        _save_episode(show, 1, 1)

        handler = self._handler()
        statuses = []
        handler.set_status = lambda status_code, reason=None: statuses.append(status_code)

        with patch("sickchill.views.index.db.DBConnection.try_select", return_value=None):
            payload = json.loads(handler.apibuilder_episodes(show.indexerid))

        self.assertEqual(payload, {})
        self.assertEqual(statuses, [503])

        recovered = json.loads(handler.apibuilder_episodes(show.indexerid))
        self.assertEqual(recovered["1"], [1])


class APITestEpisodes(unittest.TestCase):
    """
    Test episode commands for API

    This tests all episode related commands from the legacy api.
    """

    @unittest.skip("Not yet implemented")
    def test_episode(self):
        """
        Test getting detailed information about an episode using the legacy API.

        :return: None
        """

    @unittest.skip("Not yet implemented")
    def test_episode_search(self):
        """
        Test searching for an episode using the legacy API.
        The response might take some time.
        :return: None
        """

    @unittest.skip("Not yet implemented")
    def test_episode_set_status(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_episode_subtitle_search(self):
        pass


class APITestShows(unittest.TestCase):
    """
    Test shows commands for API
    """

    @unittest.skip("Not yet implemented")
    def test_shows(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_shows_stats(self):
        pass


class APITestShow(unittest.TestCase):
    """
    Test show commands for API
    """

    @unittest.skip("Not yet implemented")
    def test_show(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_add_existing(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_add_new(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_cache(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_delete(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_get_banner(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_get_fanart(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_get_network_logo(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_get_poster(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_get_quality(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_pause(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_refresh(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_season_list(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_seasons(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_set_quality(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_stats(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_show_update(self):
        pass


class APITestSickChill(unittest.TestCase):
    @unittest.skip("Not yet implemented")
    def test_sickchill(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_add_root_dir(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_check_scheduler(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_check_version(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_delete_root_dir(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_get_defaults(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_get_messages(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_get_root_dirs(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_pause_backlog(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_ping(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_restart(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_search_indexers(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_search_tvdb(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_search_tvrage(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_set_defaults(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_shutdown(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_sc_update(self):
        pass


class APITestHistory(unittest.TestCase):
    @unittest.skip("Not yet implemented")
    def test_history(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_history_clear(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_history_trim(self):
        pass


class APITestMisc(unittest.TestCase):
    @unittest.skip("Not yet implemented")
    def test_backlog(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_exceptions(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_failed(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_future(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_help(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_logs(self):
        pass

    @unittest.skip("Not yet implemented")
    def test_post_process(self):
        pass


TEST_CLASSES = {APITestEpisodes, APITestHistory, APITestMisc, APITestShow, APITestShows, APITestSickChill, ApiBuilderEpisodeLoadTests}


def run_all():
    """
    Run all tests
    :return:
    """
    unittest.main(verbosity=2)


if __name__ == "__main__":
    run_all()
