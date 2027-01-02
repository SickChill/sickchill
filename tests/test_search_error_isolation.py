"""One show's bad data must not stop daily or backlog search, and failures must be logged at ERROR."""

import datetime
import unittest
from unittest.mock import MagicMock, patch

from sickchill.search.search import search_for_needed_episodes
from sickchill.search.search_queue import BacklogQueueItem, DailySearchQueueItem
from sickchill.search.searchBacklog import BacklogSearcher

FIXED_TODAY = datetime.date(2027, 1, 2)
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

    @staticmethod
    def _run_full_backlog(shows, segments):
        """Run one full backlog pass and return the set_lastBacklog mock."""
        with (
            patch.object(BacklogSearcher, "_get_lastBacklog", return_value=0),
            patch.object(BacklogSearcher, "set_lastBacklog") as set_last,
            patch.object(BacklogSearcher, "_get_segments", side_effect=segments),
            patch("sickchill.search.searchBacklog.settings.BACKLOG_FREQUENCY", 1440),
            patch("sickchill.search.searchBacklog.settings.show_list", shows),
            patch("sickchill.search.searchBacklog.settings.searchQueueScheduler", MagicMock()),
            patch("sickchill.search.searchBacklog.logger"),
            # A fixed date, so a run across midnight can't change the expected value.
            patch("sickchill.search.searchBacklog.sc_today", return_value=FIXED_TODAY),
        ):
            BacklogSearcher().run()
        return set_last

    def test_full_pass_with_a_skipped_show_does_not_record_a_full_backlog(self):
        bad = _show("Bad Show", 1)
        good = _show("Good Show", 2)

        def segments(show, from_date):
            if show is bad:
                raise BAD_DATA
            return {1: [MagicMock()]}

        set_last = self._run_full_backlog([bad, good], segments)

        # The skipped show's older episodes stay eligible for the next full pass.
        set_last.assert_not_called()

    def test_full_pass_without_a_skipped_show_records_a_full_backlog(self):
        good = _show("Good Show", 2)

        set_last = self._run_full_backlog([good], lambda show, from_date: {1: [MagicMock()]})

        set_last.assert_called_once_with(FIXED_TODAY.toordinal())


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
