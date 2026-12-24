"""
Test history
"""

import sqlite3
import unittest
from unittest.mock import MagicMock, patch

from sickchill.common import DOWNLOADED, Quality
from sickchill.db import DBConnection
from sickchill.show.History import History
from sickchill.views.history import _posted_history_items
from tests.conftest import SickChillTestDBCase


class HistoryTests(unittest.TestCase):
    """
    Test history
    """

    def test_log_download_writes_related_episodes_for_multi_ep(self):
        """Multi-ep PP must history-log E04, E05, and E06 — not only the root."""
        history = History()
        show = MagicMock()
        show.indexerid = 299994

        def make_ep(episode_number, quality):
            ep = MagicMock()
            ep.show = show
            ep.season = 1
            ep.episode = episode_number
            # Distinct statuses so we catch accidentally logging root.status for every ep.
            ep.status = Quality.compositeStatus(DOWNLOADED, quality)
            ep.related_episodes = []
            return ep

        root = make_ep(4, Quality.SDTV)
        related_a = make_ep(5, Quality.HDTV)
        related_b = make_ep(6, Quality.FULLHDTV)
        root.related_episodes = [related_a, related_b]
        expected = [
            (root.status, 4),
            (related_a.status, 5),
            (related_b.status, 6),
        ]

        with patch.object(history, "_log_history_item") as log_item:
            history.log_download(root, "/videos/Puffin.Rock.S01E04E05E06.mkv", Quality.HDTV, group="MEMENTO", version=-1)

        self.assertEqual(log_item.call_count, 3)
        # positional: action, showid, season, episode, quality, resource, ...
        for call_args, (expected_status, expected_episode) in zip(log_item.call_args_list, expected, strict=True):
            self.assertEqual(call_args.args[0], expected_status)
            self.assertEqual(call_args.args[2], 1)  # season
            self.assertEqual(call_args.args[3], expected_episode)
            self.assertEqual(call_args.args[5], "/videos/Puffin.Rock.S01E04E05E06.mkv")

    def _history_with_failed(self, *rows):
        """History whose failed_db is, for this test only, a real in-memory table with the production schema."""
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.execute('CREATE TABLE failed ("release" TEXT, size NUMERIC, provider TEXT);')
        connection.executemany('INSERT INTO failed ("release", size, provider) VALUES (?, ?, ?)', rows)

        # trim() in __init__ queries the history table, which only exists once a DB test case has run;
        # skip it so these tests do not depend on ordering.
        with patch.object(History, "trim"):
            history = History()

        # History is a singleton, so patch failed_db for this test only; otherwise the fake leaks into later tests.
        failed_db = MagicMock()
        failed_db.select_one.side_effect = lambda query, args=None: connection.execute(query, args or []).fetchone() or []
        patcher = patch.object(history, "failed_db", failed_db)
        patcher.start()
        self.addCleanup(patcher.stop)
        return history

    def test_has_failed_matches_release_name_regardless_of_size(self):
        """A failed release must be rejected even when the search result carries no size (-1), as cache results do."""
        history = self._history_with_failed(("Show_Name_S01E01_1080p_WEB_DL_H_264_GROUP", 1773724000, "nzbGeek"))

        self.assertTrue(history.has_failed("Show.Name.S01E01.1080p.WEB-DL.H.264-GROUP"))

    def test_has_failed_false_for_release_not_recorded(self):
        history = self._history_with_failed(("Show_Name_S01E01_1080p_WEB_DL_H_264_GROUP", 1773724000, "nzbGeek"))

        self.assertFalse(history.has_failed("Show.Name.S01E01.1080p.WEB.h264-OTHER"))

    def test_dead_url_does_not_fail_the_release_name(self):
        connection = sqlite3.connect(":memory:")
        self.addCleanup(connection.close)
        connection.execute("CREATE TABLE dead_urls (url TEXT PRIMARY KEY, name TEXT, provider TEXT, date NUMERIC)")
        connection.execute('CREATE TABLE failed ("release" TEXT, size NUMERIC, provider TEXT)')

        with patch.object(History, "trim"):
            history = History()

        failed_db = MagicMock()
        failed_db.action.side_effect = lambda query, args=None: connection.execute(query, args or [])
        failed_db.select_one.side_effect = lambda query, args=None: connection.execute(query, args or []).fetchone() or []
        patcher = patch.object(history, "failed_db", failed_db)
        patcher.start()
        self.addCleanup(patcher.stop)

        history.log_dead_url("http://indexer/dead", "Show.S01E01", "Indexer")

        self.assertTrue(history.is_dead_url("http://indexer/dead"))
        self.assertFalse(history.is_dead_url("http://indexer/good"))
        self.assertFalse(history.has_failed("Show.S01E01"))


class HistoryRemoveTests(SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        # The test database is reused between tests, and these checks count every history row.
        DBConnection().action("DELETE FROM history")

    def _insert(self, date, show_id, season, episode):
        DBConnection().action(
            "INSERT INTO history (action, date, showid, season, episode, quality, resource, provider) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [DOWNLOADED, date, show_id, season, episode, 1, "file.mkv", "provider"],
        )

    def _rows(self):
        return DBConnection().select("SELECT date, showid, season, episode FROM history ORDER BY date")

    def test_posted_jquery_rows_are_read(self):
        posted = {
            "items[0][]": ["20261207164214", "450094", "1", "1"],
            "items[1][]": ["20261207164151$20261207164000", "415151", "3", "6"],
        }

        items = _posted_history_items(lambda name: posted.get(name, []))

        self.assertEqual(
            items,
            [
                {"dates": ["20261207164214"], "show_id": "450094", "season": "1", "episode": "1"},
                {"dates": ["20261207164151", "20261207164000"], "show_id": "415151", "season": "3", "episode": "6"},
            ],
        )

    def test_posted_comma_separated_items_are_read(self):
        posted = {"items": ["20261207164214,450094,1,1"]}

        items = _posted_history_items(lambda name: posted.get(name, []))

        self.assertEqual(items, [{"dates": ["20261207164214"], "show_id": "450094", "season": "1", "episode": "1"}])

    def test_remove_with_no_items_leaves_history(self):
        self._insert(20261207164214, 450094, 1, 1)

        with patch.object(History, "trim"):
            History().remove([])

        self.assertEqual(len(self._rows()), 1)

    def test_remove_deletes_each_selected_date(self):
        self._insert(20261207164214, 450094, 1, 1)
        self._insert(20261207164151, 415151, 3, 6)
        self._insert(20261207164000, 415151, 3, 6)
        self._insert(20261207163000, 111111, 1, 2)

        with patch.object(History, "trim"):
            removed = History().remove(
                [
                    {"dates": ["20261207164214"], "show_id": "450094", "season": "1", "episode": "1"},
                    {"dates": ["20261207164151", "20261207164000"], "show_id": "415151", "season": "3", "episode": "6"},
                ]
            )

        self.assertTrue(removed)

        remaining = [(row["date"], row["showid"], row["season"], row["episode"]) for row in self._rows()]
        self.assertEqual(remaining, [(20261207163000, 111111, 1, 2)])

    def test_remove_reports_a_failed_write(self):
        self._insert(20261207164214, 450094, 1, 1)

        with patch.object(History, "trim"):
            history = History()
            with patch.object(history.db, "action", return_value=[]):
                removed = history.remove([{"dates": ["20261207164214"], "show_id": "450094", "season": "1", "episode": "1"}])

        self.assertFalse(removed)
        self.assertEqual(len(self._rows()), 1)


if __name__ == "__main__":
    print("=====> Testing {0}".format(__file__))

    SUITE = unittest.TestLoader().loadTestsFromTestCase(HistoryTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)
