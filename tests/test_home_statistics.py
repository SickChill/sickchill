"""Home page episode statistics stay equal to the old per-show queries."""

import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from markupsafe import Markup

from sickchill import settings
from sickchill.common import ARCHIVED, DOWNLOADED, FAILED, SKIPPED, SNATCHED, UNAIRED, WANTED, Overview, Quality
from sickchill.db import DBConnection
from sickchill.gui import jinja_pages
from sickchill.show.Show import Show
from sickchill.views.home import (
    EPISODE_PAGE_SIZE,
    Home,
    _batch_cursor,
    cache_busted_image_url,
    clear_show_statistics_cache,
    collect_display_show_rows,
    display_show_episodes,
    display_show_scene_flags,
    episode_batch_has_more,
    home_show_row,
    show_image_urls,
    split_display_episode_batch,
)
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


def _listed_show(**overrides):
    values = {"indexerid": 7, "airs": "20:00", "network": "ABC", "show_size": 10, "status": "Returning Series"}
    values.update(overrides)
    return SimpleNamespace(**values)


def _episode_show(**overrides):
    values = {
        "air_by_date": False,
        "is_sports": False,
        "is_anime": False,
        "is_scene": False,
        "network": "",
        "airs": "",
        "get_location": "/tv/Show",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _episode(**overrides):
    values = {
        "season": 1,
        "episode": 2,
        "absolute_number": 5,
        "status": WANTED,
        "location": "",
        "airdate": 1,
        "name": "Pilot",
        "description": "",
        "hasnfo": 0,
        "hastbn": 0,
        "file_size": 0,
        "subtitles": "",
    }
    values.update(overrides)
    return values


def test_home_show_row_formats_dates_and_keeps_the_tooltip_break():
    show = _listed_show()
    when = datetime.datetime(2020, 1, 2, 3, 4, tzinfo=datetime.timezone.utc)
    stat = {"ep_airs_next": 737426, "ep_airs_prev": 737000, "ep_snatched": 1, "ep_downloaded": 4, "ep_total": 4}
    with (
        patch("sickchill.views.home.network_timezones.parse_date_time", return_value=when),
        patch("sickchill.views.home.scdatetime.scdatetime.convert_to_setting", side_effect=lambda value: value),
        patch("sickchill.views.home.scdatetime.scdatetime.scfdate", return_value="02-Jan-2020"),
    ):
        row = home_show_row(show, stat)

    assert row["next_empty"] is False
    assert row["prev_empty"] is False
    assert row["next_iso"] == when.isoformat("T")
    assert row["next_text"] == "02-Jan-2020"
    assert row["download_stat"] == "4+1 / 4"
    assert row["download_stat_tip"].count("&#013;") == 2
    assert "\n" not in row["download_stat_tip"]
    assert row["progressbar_percent"] == 100.0
    assert row["display_status"] == "Continuing"
    assert row["show_size"] == 10
    assert row["cur_total"] == 4


def test_home_show_row_empty_cell_when_the_date_raises():
    show = _listed_show(status="Ended", show_size=None)
    stat = {"ep_airs_next": 10, "ep_airs_prev": None, "ep_snatched": 0, "ep_downloaded": 0, "ep_total": 0}
    with patch("sickchill.views.home.network_timezones.parse_date_time", side_effect=ValueError("bad")):
        row = home_show_row(show, stat)

    assert row["next_empty"] is True
    assert row["next_text"] == ""
    assert row["prev_empty"] is True
    assert row["download_stat"] == "0 / 0"
    assert row["download_stat_tip"] == _("Unaired")
    assert row["progressbar_percent"] == 100.0
    assert row["display_status"] == "Ended"
    assert row["show_size"] == 0

    with patch("sickchill.views.home.network_timezones.parse_date_time", side_effect=OSError("bad")):
        raised = home_show_row(show, stat)
    assert raised["next_empty"] is True


def test_home_show_row_without_a_stat_entry_is_unaired():
    row = home_show_row(_listed_show(status="", show_size=0), None)
    assert row["download_stat"] == "0 / 0"
    assert row["download_stat_tip"] == _("Unaired")
    assert row["progressbar_percent"] == 100.0
    assert row["next_empty"] is True
    assert row["prev_empty"] is True
    assert row["display_status"] == ""


def test_display_episodes_skip_a_hidden_special_and_keep_never(monkeypatch):
    monkeypatch.setattr(settings, "DISPLAY_SHOW_SPECIALS", False)
    monkeypatch.setattr(settings, "DOWNLOAD_URL", "")
    show = _episode_show()
    special = _episode(season=0, episode=1)
    regular = _episode(season=1, episode=3, airdate=1)
    source = [special, regular]
    rendered = display_show_episodes(show, source, {"0x1": 1, "1x3": 1}, {}, {}, {}, {})

    assert source[0]["season"] == 0
    assert [row["ep_str"] for row in rendered] == ["1x3"]
    assert rendered[0]["air_kind"] == "never"
    assert rendered[0]["cur_status"] == WANTED
    assert rendered[0]["cur_quality"] == Quality.NONE

    monkeypatch.setattr(settings, "DISPLAY_SHOW_SPECIALS", True)
    shown = display_show_episodes(show, source, {"0x1": 1, "1x3": 1}, {}, {}, {}, {})
    assert [row["ep_str"] for row in shown] == ["0x1", "1x3"]


def test_display_episodes_scene_show_uses_xem_defaults(monkeypatch):
    monkeypatch.setattr(settings, "DISPLAY_SHOW_SPECIALS", False)
    monkeypatch.setattr(settings, "DOWNLOAD_URL", "")
    show = _episode_show(is_scene=True)
    row = _episode(season=1, episode=2, absolute_number=9)
    rendered = display_show_episodes(show, [row], {"1x2": 1}, {}, {(1, 2): (3, 4)}, {}, {9: 12})

    assert rendered[0]["default_season"] == 3
    assert rendered[0]["default_episode"] == 4
    assert rendered[0]["default_absolute_number"] == 12
    assert rendered[0]["season_number"] == 3
    assert rendered[0]["episode_number"] == 4
    assert rendered[0]["default_episode_numbering"] is True
    assert rendered[0]["sc_absolute"] == 12
    assert rendered[0]["default_absolute_numbering"] is True
    scene, scene_anime = display_show_scene_flags(show)
    assert scene is True
    assert scene_anime is False


def test_display_episodes_skip_a_row_without_a_category(monkeypatch):
    monkeypatch.setattr(settings, "DISPLAY_SHOW_SPECIALS", True)
    monkeypatch.setattr(settings, "DOWNLOAD_URL", "")
    assert display_show_episodes(_episode_show(), [_episode()], {}, {}, {}, {}, {}) == []


def test_display_episode_location_stays_text(monkeypatch):
    monkeypatch.setattr(settings, "DISPLAY_SHOW_SPECIALS", False)
    monkeypatch.setattr(settings, "DOWNLOAD_URL", "")
    show = _episode_show()
    row = _episode(location="/tv/Show/Season 1/ep.mkv")
    rendered = display_show_episodes(show, [row], {"1x2": 1}, {}, {}, {}, {})

    assert rendered[0]["name"] == "Pilot"
    assert rendered[0]["episode_location"] == "Season 1/ep.mkv"
    episode_text = rendered[0]["episode_text"]
    assert isinstance(episode_text, Markup)
    assert str(jinja_pages._format_value(episode_text, (), False)) == '<span title="Season 1/ep.mkv" class="addQTip">2</span>'
    assert rendered[0]["location"] == "/tv/Show/Season 1/ep.mkv"

    hostile = _episode(location='/tv/Show/Season 1/room "a" <b>.mkv', name="I'm Robbing the House")
    marked = display_show_episodes(show, [hostile], {"1x2": 1}, {}, {}, {}, {})
    assert marked[0]["name"] == "I'm Robbing the House"
    assert str(jinja_pages._format_value(marked[0]["episode_text"], (), False)) == (
        '<span title="Season 1/room &#34;a&#34; &lt;b&gt;.mkv" class="addQTip">2</span>'
    )


def test_edit_show_image_url_joins_timestamp_onto_versioned_url():
    show = SimpleNamespace(show_image_url=lambda which: f"cache/images/{which}.jpg")
    versioned = cache_busted_image_url(lambda path: f"/{path}?v=digest", show, "poster", True)
    assert versioned.startswith("/cache/images/poster.jpg?v=digest&t=")
    assert versioned.count("?") == 1

    plain = cache_busted_image_url(lambda path: f"/{path}", show, "banner", True)
    assert plain.startswith("/cache/images/banner.jpg?t=")
    assert "&" not in plain

    unchanged = cache_busted_image_url(lambda path: f"/{path}?v=digest", show, "fanart", False)
    assert unchanged == "/cache/images/fanart.jpg?v=digest"


def test_edited_show_image_urls_reload_replaced_files():
    show = SimpleNamespace(show_image_url=lambda which: f"cache/images/{which}.jpg")
    plain = show_image_urls(lambda path: f"/{path}?v=digest", show, False)
    assert plain["fanart_url"] == "/cache/images/fanart.jpg?v=digest"
    assert plain["poster_url"] == "/cache/images/poster_thumb.jpg?v=digest"
    assert plain["banner_url"] == "/cache/images/banner.jpg?v=digest"
    assert "t=" not in plain["banner_url"]

    edited = show_image_urls(lambda path: f"/{path}?v=digest", show, True)
    assert edited["fanart_url"].startswith("/cache/images/fanart.jpg?v=digest&t=")
    assert edited["poster_url"].startswith("/cache/images/poster_thumb.jpg?v=digest&t=")
    assert edited["banner_url"].startswith("/cache/images/banner.jpg?v=digest&t=")
    stamp = edited["fanart_url"].rsplit("t=", 1)[1]
    assert edited["poster_url"].endswith("t=" + stamp)

    missing = show_image_urls(lambda path: f"/{path}", show, True)
    assert missing["poster_url"].startswith("/cache/images/poster_thumb.jpg?t=")
    assert "&" not in missing["poster_url"]


def test_episode_batch_keeps_the_first_page_under_one_limit():
    rows = [{"season": 1, "episode": number} for number in range(150, 0, -1)]
    continued, fresh, consumed = split_display_episode_batch(rows, 0, 500)
    assert continued == []
    assert len(fresh) == EPISODE_PAGE_SIZE
    assert consumed == EPISODE_PAGE_SIZE

    continued, fresh, consumed = split_display_episode_batch(rows, 100, 100)
    assert len(continued) == 50
    assert fresh == []
    assert consumed == 50
    assert continued[0]["episode"] == 50

    past, later, consumed = split_display_episode_batch(rows, 150, 100)
    assert past == []
    assert later == []
    assert consumed == 0


def test_episode_batch_has_more_follows_the_cursor_when_deletions_shrink_the_list():
    rows = [{"season": 1, "episode": number} for number in range(10, 0, -1)]
    # Twelve rows were sent, then deletions shrank the list to 10. The cursor is still 1x7.
    assert episode_batch_has_more(rows, 12, 2, after=(1, 7)) is True
    assert episode_batch_has_more(rows, 12, 100, after=(1, 7)) is False
    assert episode_batch_has_more(rows, 12, 2, after=(1, 1)) is False
    assert episode_batch_has_more(rows, 6, 2) is True
    assert episode_batch_has_more(rows, 12, 2) is False


def test_episode_batch_opens_the_next_season_after_the_current_one():
    rows = [
        {"season": 3, "episode": 2},
        {"season": 3, "episode": 1},
        {"season": 2, "episode": 5},
        {"season": 2, "episode": 4},
    ]
    continued, fresh, consumed = split_display_episode_batch(rows, 1, 2)
    assert [row["episode"] for row in continued] == [1]
    assert [row["season"] for row in fresh] == [2]
    assert consumed == 2


def test_episode_batch_resumes_after_the_clients_last_episode():
    rows = [
        {"season": 3, "episode": 3},
        {"season": 3, "episode": 2},
        {"season": 3, "episode": 1},
        {"season": 2, "episode": 2},
        {"season": 2, "episode": 1},
    ]
    # 3x3 was inserted above the rows the client already rendered through 3x1.
    continued, fresh, consumed = split_display_episode_batch(rows, 2, 2, continue_season=3, after=(3, 1))
    assert continued == []
    assert [(row["season"], row["episode"]) for row in fresh] == [(2, 2), (2, 1)]
    assert consumed == 2

    # The open table is still season 3, so 3x1 stays on that table and 2x4 opens the next one.
    same_season = [
        {"season": 3, "episode": 2},
        {"season": 3, "episode": 1},
        {"season": 2, "episode": 4},
    ]
    continued, fresh, consumed = split_display_episode_batch(same_season, 1, 2, continue_season=3, after=(3, 2))
    assert [(row["season"], row["episode"]) for row in continued] == [(3, 1)]
    assert [(row["season"], row["episode"]) for row in fresh] == [(2, 4)]
    assert consumed == 2


def test_episode_batch_does_not_append_a_different_season_than_the_client_has_open():
    rows = [
        {"season": 2, "episode": 2},
        {"season": 2, "episode": 1},
        {"season": 1, "episode": 3},
    ]
    # Offset 1 would read season 2 from the previous row. The client's open table is season 4.
    continued, fresh, consumed = split_display_episode_batch(rows, 1, 2, continue_season=4, after=(4, 1))
    assert continued == []
    assert [(row["season"], row["episode"]) for row in fresh] == [(2, 2), (2, 1)]
    assert consumed == 2

    # 3x1 was deleted. Resume at the next older episode instead of repeating 3x2.
    deleted = [
        {"season": 3, "episode": 2},
        {"season": 2, "episode": 5},
    ]
    continued, fresh, consumed = split_display_episode_batch(deleted, 5, 2, continue_season=3, after=(3, 1))
    assert continued == []
    assert [(row["season"], row["episode"]) for row in fresh] == [(2, 5)]
    assert consumed == 1

    done, later, consumed = split_display_episode_batch(deleted, 1, 2, continue_season=2, after=(2, 5))
    assert done == []
    assert later == []
    assert consumed == 0

    assert _batch_cursor("0", "1") == (0, 1)
    assert _batch_cursor("", "1") is None
    specials = [
        {"season": 1, "episode": 1},
        {"season": 0, "episode": 2},
        {"season": 0, "episode": 1},
    ]
    continued, fresh, consumed = split_display_episode_batch(specials, 1, 2, continue_season=0, after=(0, 2))
    assert [(row["season"], row["episode"]) for row in continued] == [(0, 1)]
    assert fresh == []
    assert consumed == 1


def test_collect_display_show_rows_skips_a_blank_overview():
    show = SimpleNamespace(get_overview=lambda status: status)
    rows = [
        {"season": 2, "episode": 1, "status": Overview.WANTED},
        {"season": 1, "episode": 1, "status": None},
    ]
    displayable, categories, counts = collect_display_show_rows(show, rows)
    assert displayable == [rows[0]]
    assert categories == {"2x1": Overview.WANTED}
    assert counts[Overview.WANTED] == 1
    assert sum(counts.values()) == 1


def _render_episode_batch(**overrides):
    monkey = overrides.pop("monkeypatch")
    monkey.setattr(settings, "DISPLAY_SHOW_SPECIALS", False)
    monkey.setattr(settings, "DISPLAY_ALL_SEASONS", False)
    monkey.setattr(settings, "DOWNLOAD_URL", "")
    monkey.setattr(settings, "USE_FAILED_DOWNLOADS", False)
    monkey.setattr(settings, "USE_SUBTITLES", False)
    monkey.setattr(settings, "USE_KODI", False)
    monkey.setattr(settings, "KODI_HOST", "")
    show = _episode_show()
    show.indexerid = 9
    show.subtitles = False
    row = _episode()
    formatted = display_show_episodes(show, [row], {"1x2": Overview.WANTED}, {}, {}, {}, {})
    context = {
        "continue_rows": [],
        "season_rows": [],
        "episode_rows": [],
        "episode_append": True,
        "sql_results": [row],
        "show": show,
        "scene": False,
        "scene_anime": False,
        "epCats": {"1x2": Overview.WANTED},
        "batch_count": 1,
        "batch_has_more": 0,
        "batch_next_offset": 2,
        "total_episodes": 3,
        "static_url": lambda path: "/" + path,
    }
    context.update(overrides)
    if context["continue_rows"] == [] and "continue_rows" not in overrides and context["season_rows"] == []:
        context["continue_rows"] = formatted
    jinja_pages.clear_cache()
    return jinja_pages.render_template("inc_display_show_episode_batch.html", context), formatted


def test_episode_batch_template_appends_rows_and_new_seasons(monkeypatch):
    continued_html, formatted = _render_episode_batch(monkeypatch=monkeypatch)
    assert 'class="episode-batch"' in continued_html
    assert "episode-batch-continue" in continued_html
    assert "episode-batch-seasons" not in continued_html
    assert 'data-count="1"' in continued_html
    assert 'data-has-more="0"' in continued_html
    assert 'data-next-offset="2"' in continued_html
    assert "S1E2" in continued_html
    assert "wanted" in continued_html

    season_html, _formatted = _render_episode_batch(monkeypatch=monkeypatch, continue_rows=[], season_rows=formatted, episode_rows=formatted)
    assert "episode-batch-seasons" in season_html
    assert "seasonheader" in season_html
    assert 'id="season-1"' in season_html
    assert "collapse in" not in season_html
    assert "collapseSeason-1" in season_html


def test_season_tables_close_only_when_a_season_is_already_open(monkeypatch):
    monkeypatch.setattr(settings, "DISPLAY_SHOW_SPECIALS", False)
    monkeypatch.setattr(settings, "DOWNLOAD_URL", "")
    show = _episode_show()
    skipped = _episode(season=4, episode=9, name="Skipped")
    newer = _episode(season=2, episode=1, name="Newer")
    older = _episode(season=1, episode=1, name="Older")
    formatted = display_show_episodes(
        show,
        [newer, older],
        {"2x1": Overview.WANTED, "1x1": Overview.WANTED},
        {},
        {},
        {},
        {},
    )
    html, _formatted = _render_episode_batch(
        monkeypatch=monkeypatch,
        continue_rows=[],
        season_rows=formatted,
        episode_rows=formatted,
        episode_append=False,
        sql_results=[skipped, newer, older],
        epCats={"2x1": Overview.WANTED, "1x1": Overview.WANTED},
    )
    body = html.split("episode-batch-seasons", 1)[1]
    # The first displayed season is not sql_results[0]. Closing tags wait until curSeason is set.
    assert body.find('id="season-2"') < body.find("</tbody>") < body.find('id="season-1"')


if __name__ == "__main__":
    unittest.main()
