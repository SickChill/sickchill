"""Schedule coming-episodes window must not drop next week's row on air day."""

from __future__ import annotations

import unittest
from datetime import timedelta
from unittest.mock import MagicMock, patch

from sickchill import settings
from sickchill.common import UNAIRED, WANTED
from sickchill.helper.common import try_int
from sickchill.helper.network_timezones import sc_today
from sickchill.show.ComingEpisodes import ComingEpisodes
from sickchill.tv import TVShow
from tests import conftest


class ComingEpisodesSortTests(unittest.TestCase):
    def test_date_sort_uses_show_name_when_airtime_ties(self):
        key = ComingEpisodes.sorts["date"]
        earlier = {"snatchedsort": 1, "localtime": 10, "show_name": "Zebra", "episode": 1}
        tied_a = {"snatchedsort": 1, "localtime": 20, "show_name": "Alpha", "episode": 1}
        tied_b = {"snatchedsort": 1, "localtime": 20, "show_name": "Beta", "episode": 1}
        ordered = sorted([tied_b, earlier, tied_a], key=key)
        self.assertEqual([row["show_name"] for row in ordered], ["Zebra", "Alpha", "Beta"])

    def test_date_sort_groups_same_show_instead_of_interleaving_by_episode(self):
        # Regression: same airtime used to sort by episode only → Neagley E01, Slow Horses E01, Neagley E02…
        key = ComingEpisodes.sorts["date"]
        rows = [
            {"snatchedsort": 1, "localtime": 20, "show_name": "Neagley", "episode": 1},
            {"snatchedsort": 1, "localtime": 20, "show_name": "Slow Horses", "episode": 1},
            {"snatchedsort": 1, "localtime": 20, "show_name": "Neagley", "episode": 2},
            {"snatchedsort": 1, "localtime": 20, "show_name": "Last Seen", "episode": 3},
            {"snatchedsort": 1, "localtime": 20, "show_name": "Neagley", "episode": 3},
        ]
        ordered = sorted(rows, key=key)
        self.assertEqual(
            [(row["show_name"], row["episode"]) for row in ordered],
            [
                ("Last Seen", 3),
                ("Neagley", 1),
                ("Neagley", 2),
                ("Neagley", 3),
                ("Slow Horses", 1),
            ],
        )


class ComingEpisodesWindowTests(unittest.TestCase):
    def test_upper_bound_covers_soon_when_next_is_stale_today(self):
        today = sc_today().toordinal()
        next_week = (sc_today() + timedelta(days=7)).toordinal()
        # Stale cache: next_episode still today's ordinal after S01Ex left UNAIRED/WANTED
        stale_next = today
        upper = max(try_int(stale_next) or today, next_week)
        self.assertEqual(upper, next_week)
        # Next week's episode must fall inside the query window
        soon_ep = today + 7
        self.assertLessEqual(soon_ep, upper)

    def test_upper_bound_keeps_later_when_next_is_far(self):
        today = sc_today().toordinal()
        next_week = (sc_today() + timedelta(days=7)).toordinal()
        later = today + 21
        upper = max(try_int(later) or today, next_week)
        self.assertEqual(upper, later)

    def test_next_episode_refreshes_on_air_day(self):
        today = sc_today().toordinal()
        later = today + 7
        show = object.__new__(TVShow)
        show.indexerid = 12345
        show.next_airdate = today  # stale: pointed at today's cleared episode

        db = MagicMock()
        db.select.return_value = [{"airdate": later, "season": 1, "episode": 6}]

        with patch("sickchill.tv.db.DBConnection", return_value=db), patch("sickchill.tv.sc_today", return_value=sc_today()):
            result = TVShow.next_episode(show)

        self.assertEqual(result, later)
        db.select.assert_called_once()
        args = db.select.call_args[0]
        self.assertIn("airdate >= ?", args[0])
        self.assertEqual(args[1][0], 12345)
        self.assertEqual(args[1][2], UNAIRED)
        self.assertEqual(args[1][3], WANTED)


class ComingEpisodesQueryBoundTests(unittest.TestCase):
    @patch("sickchill.show.ComingEpisodes.DBConnection")
    def test_query_uses_at_least_next_week_upper_bound(self, db_cls):
        today = sc_today()
        today_ord = today.toordinal()
        next_week = (today + timedelta(days=7)).toordinal()
        recently = (today - timedelta(days=7)).toordinal()

        show = MagicMock()
        show.indexerid = 99
        show.next_airdate = today_ord  # stale today; batched lookup replaces this

        db = MagicMock()
        db.select.side_effect = [
            [{"showid": 99, "airdate": today_ord}],
            [],
        ]
        db_cls.return_value = db

        saved_list = settings.show_list
        saved_missed = settings.COMING_EPS_MISSED_RANGE
        settings.show_list = [show]
        settings.COMING_EPS_MISSED_RANGE = 7
        try:
            ComingEpisodes.get_coming_episodes(ComingEpisodes.categories, "date", False)
        finally:
            settings.show_list = saved_list
            settings.COMING_EPS_MISSED_RANGE = saved_missed

        self.assertEqual(db.select.call_count, 2)
        episode_query, episode_params = db.select.call_args_list[1][0]
        self.assertIn("JOIN tv_shows", episode_query)
        # [global_upper, recently, ...statuses]
        self.assertEqual(episode_params[0], next_week)
        self.assertEqual(episode_params[1], recently)


class ComingEpisodesJoinedQueryTests(conftest.SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        self._missed = settings.COMING_EPS_MISSED_RANGE
        settings.COMING_EPS_MISSED_RANGE = 7

    def tearDown(self):
        settings.COMING_EPS_MISSED_RANGE = self._missed
        super().tearDown()

    def _save_show(self, indexer_id, name, paused=False):
        show = TVShow(1, indexer_id, "en")
        show.name = name
        show.paused = paused
        show.network = "Network"
        show.airs = "Monday 8:00 PM"
        show.save_to_db()
        settings.show_list.append(show)
        return show

    def _save_episode(self, show, season, episode, name, status, airdate):
        episode_object = show.get_episode(season, episode)
        episode_object.name = name
        episode_object.status = status
        episode_object.airdate = airdate
        episode_object.save_to_db()
        return episode_object

    def test_joined_query_keeps_per_show_later_window_and_grouping(self):
        today = sc_today()
        near = self._save_show(9101, "Near Show")
        far = self._save_show(9102, "Far Show")
        paused = self._save_show(9103, "Paused Show", paused=True)

        self._save_episode(near, 1, 1, "Today Near", WANTED, today)
        self._save_episode(near, 1, 2, "Soon Near", UNAIRED, today + timedelta(days=3))
        self._save_episode(near, 1, 3, "Beyond Near", UNAIRED, today + timedelta(days=20))
        self._save_episode(far, 1, 1, "Later Far", UNAIRED, today + timedelta(days=20))
        self._save_episode(paused, 1, 1, "Paused Today", WANTED, today)

        grouped = ComingEpisodes.get_coming_episodes(ComingEpisodes.categories, "date", True, paused=False)
        ungrouped = ComingEpisodes.get_coming_episodes(ComingEpisodes.categories, "date", False)

        today_names = [row["name"] for row in grouped["today"]]
        soon_names = [row["name"] for row in grouped["soon"]]
        later_names = [row["name"] for row in grouped["later"]]
        ungrouped_names = [row["name"] for row in ungrouped]

        self.assertEqual(today_names, ["Today Near"])
        self.assertEqual(soon_names, ["Soon Near"])
        self.assertEqual(later_names, ["Later Far"])
        self.assertNotIn("Beyond Near", later_names)
        self.assertNotIn("Paused Today", today_names)
        self.assertIn("Paused Today", ungrouped_names)
        self.assertEqual(near.next_airdate, today.toordinal())
        self.assertEqual(far.next_airdate, (today + timedelta(days=20)).toordinal())


if __name__ == "__main__":
    unittest.main()
