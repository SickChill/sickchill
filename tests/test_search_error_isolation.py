"""One show's bad data must not stop daily or backlog search, and failures must be logged at ERROR."""

import unittest
from unittest.mock import MagicMock, patch

from sickchill.search.search import search_for_needed_episodes
from sickchill.search.search_queue import BacklogQueueItem, DailySearchQueueItem
from sickchill.search.searchBacklog import BacklogSearcher

BAD_DATA = TypeError("int() argument must be a string, a bytes-like object or a real number, not 'NoneType'")


def _show(name, indexerid):
    show = MagicMock()
    show.name = name
    show.indexerid = indexerid
    show.paused = False
    show.is_anime = False
    return show


def _provider():
    provider = MagicMock()
    provider.name = "FakeProvider"
    provider.is_active = True
    provider.enable_daily = True
    provider.can_daily = True
    provider.search_rss.return_value = {}
    return provider


class DailySearchShowIsolationTests(unittest.TestCase):
    def test_bad_show_is_skipped_and_the_rest_are_searched(self):
        bad = _show("Bad Show", 1)
        good = _show("Good Show", 2)
        good_episode = MagicMock()

        def wanted(show, from_date):
            if show is bad:
                raise BAD_DATA
            return [good_episode]

        provider = _provider()
        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch("sickchill.search.search.settings.show_list", [bad, good]),
            patch("sickchill.search.search.settings.RANDOMIZE_PROVIDERS", False),
            patch("sickchill.search.search.settings.DOWNLOAD_PROPERS", False),
            patch("sickchill.search.search.wanted_episodes", side_effect=wanted) as wanted_mock,
            patch("sickchill.search.search.logger") as log,
        ):
            search_for_needed_episodes()

        self.assertEqual([call.args[0] for call in wanted_mock.call_args_list], [bad, good])
        provider.cache.update_cache.assert_called_once()
        provider.search_rss.assert_called_once_with([good_episode])
        errors = [call.args[0] for call in log.error.call_args_list]
        self.assertEqual(len(errors), 1)
        self.assertIn("Bad Show", errors[0])
        self.assertIn("NoneType", errors[0])


class BacklogShowIsolationTests(unittest.TestCase):
    def test_bad_show_is_skipped_and_the_rest_are_queued(self):
        bad = _show("Bad Show", 1)
        good = _show("Good Show", 2)
        good_segment = [MagicMock()]

        def segments(show, from_date):
            if show is bad:
                raise BAD_DATA
            return {1: good_segment}

        queue = MagicMock()
        with (
            patch.object(BacklogSearcher, "_get_lastBacklog", return_value=0),
            patch.object(BacklogSearcher, "set_lastBacklog"),
            patch.object(BacklogSearcher, "_get_segments", side_effect=segments),
            patch("sickchill.search.searchBacklog.settings.BACKLOG_FREQUENCY", 1440),
            patch("sickchill.search.searchBacklog.settings.show_list", [bad, good]),
            patch("sickchill.search.searchBacklog.settings.searchQueueScheduler", MagicMock(action=queue)),
            patch("sickchill.search.searchBacklog.logger") as log,
        ):
            searcher = BacklogSearcher()
            searcher.run()

        queued = [call.args[0] for call in queue.add_item.call_args_list]
        self.assertEqual(len(queued), 1)
        self.assertIsInstance(queued[0], BacklogQueueItem)
        self.assertIs(queued[0].show, good)
        self.assertIs(queued[0].segment, good_segment)
        self.assertFalse(searcher.amActive)
        errors = [call.args[0] for call in log.error.call_args_list]
        self.assertEqual(len(errors), 1)
        self.assertIn("Bad Show", errors[0])


class QueueItemErrorLoggingTests(unittest.TestCase):
    def test_daily_search_failure_is_logged_at_error(self):
        with (
            patch("sickchill.search.search_queue.search.search_for_needed_episodes", side_effect=BAD_DATA),
            patch("sickchill.search.search_queue.logger") as log,
        ):
            item = DailySearchQueueItem()
            item.run()

        self.assertFalse(item.success)
        errors = [call.args[0] for call in log.error.call_args_list]
        self.assertEqual(len(errors), 1)
        self.assertIn("Daily search failed", errors[0])
        self.assertIn("NoneType", errors[0])
        # The traceback still goes to DEBUG.
        self.assertTrue(any("Traceback" in call.args[0] for call in log.debug.call_args_list))

    def test_backlog_item_failure_is_logged_at_error(self):
        show = _show("Bad Show", 1)
        episode = MagicMock()
        with (
            patch("sickchill.search.search_queue._backlog_blocked", return_value=set()),
            patch("sickchill.search.search_queue._still_allowed", return_value=True),
            patch("sickchill.search.search_queue.search.search_providers", side_effect=BAD_DATA),
            patch("sickchill.search.search_queue.logger") as log,
        ):
            item = BacklogQueueItem(show, [episode])
            item.run()

        errors = [call.args[0] for call in log.error.call_args_list]
        self.assertEqual(len(errors), 1)
        self.assertIn("Backlog search failed for [Bad Show]", errors[0])


if __name__ == "__main__":
    unittest.main()
