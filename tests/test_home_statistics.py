"""Home page episode statistics stay equal to the old per-show queries."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sickchill import settings
from sickchill.common import ARCHIVED, DOWNLOADED, FAILED, SKIPPED, SNATCHED, UNAIRED, WANTED, Quality
from sickchill.db import DBConnection
from sickchill.show.Show import Show
from sickchill.views.home import Home, clear_show_statistics_cache
from tests.conftest import SickChillTestDBCase

_TODAY = 20000
_SHOW = 501
_SHOW_FUTURE = 502
_SHOW_EMPTY = 503


def _day():
    return SimpleNamespace(toordinal=lambda: _TODAY)


def _status(base, quality=Quality.SDTV):
    return Quality.compositeStatus(base, quality)


def _legacy_show_statistics(today, display_specials):
    """The previous correlated query, kept here as the equivalence oracle."""
    status_quality = "(" + ",".join(str(x) for x in Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST) + ")"
    status_download = "(" + ",".join(str(x) for x in Quality.DOWNLOADED + Quality.ARCHIVED) + ")"
    season_sql = (" AND season > 0", "")[display_specials]
    today_text = str(today)
    sql = "SELECT showid,"
    sql += (
        " (SELECT COUNT(*) FROM tv_episodes WHERE showid=tv_eps.showid AND season > 0 AND episode > 0 AND airdate > 1 AND status IN "
        + status_quality
        + ") AS ep_snatched,"
    )
    sql += (
        " (SELECT COUNT(*) FROM tv_episodes WHERE showid=tv_eps.showid AND season > 0 AND episode > 0 AND airdate > 1 AND status IN "
        + status_download
        + ") AS ep_downloaded,"
    )
    sql += " (SELECT COUNT(*) FROM tv_episodes WHERE showid=tv_eps.showid AND season > 0 AND episode > 0 AND airdate > 1"
    sql += " AND ((airdate <= " + today_text + " AND status IN (" + ",".join([str(SKIPPED), str(WANTED), str(FAILED)]) + "))"
    sql += " OR (status IN " + status_quality + ") OR (status IN " + status_download + "))) AS ep_total,"
    sql += " (SELECT airdate FROM tv_episodes WHERE showid=tv_eps.showid AND airdate >= " + today_text
    sql += season_sql + " AND status IN (" + ",".join([str(UNAIRED), str(WANTED)]) + ") ORDER BY airdate ASC LIMIT 1) AS ep_airs_next,"
    sql += " (SELECT airdate FROM tv_episodes WHERE showid=tv_eps.showid AND airdate > 1"
    sql += season_sql + f" AND status <> {UNAIRED} ORDER BY airdate DESC LIMIT 1) AS ep_airs_prev"
    sql += " FROM tv_episodes tv_eps GROUP BY showid"
    return DBConnection().select(sql)


class HomeStatisticsTests(SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        clear_show_statistics_cache()
        settings.DISPLAY_SHOW_SPECIALS = False
        self.connection = DBConnection()
        self.connection.action("DELETE FROM tv_episodes")
        rows = [
            # Counts: one downloaded, one snatched, one past wanted, one skipped today, one raw failed.
            (_SHOW, 1, 1, 19000, _status(DOWNLOADED)),
            (_SHOW, 1, 2, 19500, _status(SNATCHED)),
            (_SHOW, 1, 3, 18000, WANTED),
            (_SHOW, 1, 4, 21000, WANTED),
            (_SHOW, 1, 5, 20500, UNAIRED),
            (_SHOW, 1, 6, _TODAY, SKIPPED),
            (_SHOW, 1, 7, 17000, FAILED),
            # Quality-qualified failed is not the raw FAILED value the old total uses.
            (_SHOW, 1, 8, 16000, _status(FAILED)),
            # airdate 1 is excluded from counts and from the previous-air search.
            (_SHOW, 1, 9, 1, _status(DOWNLOADED)),
            # episode 0 is excluded from counts, but it is still a previous-air candidate.
            (_SHOW, 1, 0, 22000, WANTED),
            # Specials affect only next/prev, and only while display specials is on.
            (_SHOW, 0, 1, 15000, _status(ARCHIVED)),
            (_SHOW, 0, 2, 20300, WANTED),
            (_SHOW_FUTURE, 1, 1, 30000, UNAIRED),
            (_SHOW_EMPTY, 1, 1, 1000, UNAIRED),
        ]
        self.connection.mass_action([("INSERT INTO tv_episodes (showid, season, episode, airdate, status) VALUES (?, ?, ?, ?, ?)", row) for row in rows])

    def tearDown(self):
        clear_show_statistics_cache()
        settings.DISPLAY_SHOW_SPECIALS = False
        super().tearDown()

    def _stats(self):
        with patch("sickchill.views.home.sc_today", _day):
            return Home.show_statistics()

    def test_counts_and_airdates_match_the_old_query(self):
        for display_specials in (False, True):
            with self.subTest(display_specials=display_specials):
                clear_show_statistics_cache()
                settings.DISPLAY_SHOW_SPECIALS = display_specials
                show_stat, max_download_count = self._stats()
                legacy = {row["showid"]: row for row in _legacy_show_statistics(_TODAY, display_specials)}
                self.assertEqual(set(show_stat), set(legacy))
                for showid, old in legacy.items():
                    new = show_stat[showid]
                    for key in ("ep_snatched", "ep_downloaded", "ep_total", "ep_airs_next", "ep_airs_prev"):
                        self.assertEqual(new[key], old[key], f"{showid} {key}")
                self.assertEqual(max_download_count, max(1000, max(row["ep_total"] for row in legacy.values())) * 100)

    def test_known_show_counts_and_specials_switch(self):
        show_stat, max_download_count = self._stats()
        row = show_stat[_SHOW]
        self.assertEqual(row["ep_snatched"], 1)
        self.assertEqual(row["ep_downloaded"], 1)
        self.assertEqual(row["ep_total"], 5)
        self.assertEqual(row["ep_airs_next"], 20500)
        self.assertEqual(row["ep_airs_prev"], 22000)
        self.assertEqual(show_stat[_SHOW_FUTURE]["ep_airs_next"], 30000)
        self.assertIsNone(show_stat[_SHOW_FUTURE]["ep_airs_prev"])
        self.assertEqual(show_stat[_SHOW_EMPTY]["ep_total"], 0)
        self.assertIsNone(show_stat[_SHOW_EMPTY]["ep_airs_next"])
        self.assertEqual(max_download_count, 100000)

        clear_show_statistics_cache()
        settings.DISPLAY_SHOW_SPECIALS = True
        show_stat, _max_download_count = self._stats()
        self.assertEqual(show_stat[_SHOW]["ep_total"], 5)
        self.assertEqual(show_stat[_SHOW]["ep_airs_next"], 20300)
        self.assertEqual(show_stat[_SHOW]["ep_airs_prev"], 22000)

    def test_cache_reuses_the_scan_until_the_ttl_or_specials_change(self):
        clock = {"now": 1000.0}

        def monotonic():
            return clock["now"]

        with patch("sickchill.views.home.sc_today", _day), patch("sickchill.views.home.time.monotonic", monotonic):
            first, _max_download_count = Home.show_statistics()
            self.connection.action(
                "INSERT INTO tv_episodes (showid, season, episode, airdate, status) VALUES (?, ?, ?, ?, ?)",
                [_SHOW, 1, 20, 18900, _status(DOWNLOADED)],
            )
            clock["now"] = 1030.0
            second, _max_download_count = Home.show_statistics()
            self.assertEqual(second[_SHOW]["ep_downloaded"], first[_SHOW]["ep_downloaded"])

            clock["now"] = 1061.0
            third, _max_download_count = Home.show_statistics()
            self.assertEqual(third[_SHOW]["ep_downloaded"], 2)

            settings.DISPLAY_SHOW_SPECIALS = True
            switched, _max_download_count = Home.show_statistics()
            self.assertEqual(switched[_SHOW]["ep_airs_next"], 20300)

    def test_overall_stats_uses_the_header_rules(self):
        continuing = SimpleNamespace(paused=0, status="Continuing")
        paused = SimpleNamespace(paused=1, status="Continuing")
        ended = SimpleNamespace(paused=0, status="Ended")
        settings.show_list = [continuing, paused, ended]
        with patch("sickchill.helper.network_timezones.sc_today", _day):
            stats = Show.overall_stats()

        self.assertEqual(stats["episodes"]["downloaded"], 1)
        self.assertEqual(stats["episodes"]["snatched"], 1)
        # Header total does not include raw FAILED. The home per-show total does.
        self.assertEqual(stats["episodes"]["total"], 4)
        self.assertEqual(stats["shows"]["active"], 1)
        self.assertEqual(stats["shows"]["total"], 3)

    def test_empty_library_keeps_the_progress_floor(self):
        self.connection.action("DELETE FROM tv_episodes")
        clear_show_statistics_cache()
        show_stat, max_download_count = self._stats()
        self.assertEqual(show_stat, {})
        self.assertEqual(max_download_count, 100000)


if __name__ == "__main__":
    unittest.main()
