"""Specials (season 0) keep the same search/retry actions and S00Exx strings."""

from __future__ import annotations

import datetime
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sickchill import settings
from sickchill.common import ANIME_ABSOLUTE, ANIME_NONE, DOWNLOADED, WANTED, Quality
from sickchill.gui import jinja_pages
from sickchill.providers.bjshare import search_query
from sickchill.providers.GenericProvider import GenericProvider, _episode_is_special
from sickchill.providers.jackett import Provider as JackettProvider
from sickchill.providers.newznab import NewznabProvider
from sickchill.search.search_queue import FailedQueueItem, ManualSearchQueueItem
from sickchill.views.common import default_context
from sickchill.views.home import Home, display_show_episodes


def _show(**overrides):
    values = {
        "anime": ANIME_NONE,
        "air_by_date": False,
        "sports": False,
        "scene": False,
        "name": "Death in Paradise",
        "is_anime": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _episode(season=0, episode=11, show=None, **overrides):
    values = {
        "show": show or _show(),
        "season": season,
        "episode": episode,
        "scene_season": season,
        "scene_episode": episode,
        "scene_absolute_number": 0,
        "absolute_number": 0,
        "airdate": datetime.date(2026, 12, 25),
        "pretty_name": f"Death in Paradise S{season:02}E{episode:02}",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _display_show():
    return SimpleNamespace(
        indexerid=42,
        air_by_date=False,
        is_sports=False,
        is_anime=False,
        is_scene=False,
        network="",
        airs="",
        get_location="/tv/Death in Paradise",
        subtitles=False,
        season_folders=False,
    )


def _display_row(season, episode, status):
    return {
        "season": season,
        "episode": episode,
        "absolute_number": 0,
        "status": status,
        "location": "",
        "airdate": 1,
        "name": "Special",
        "description": "",
        "hasnfo": 0,
        "hastbn": 0,
        "file_size": 0,
        "subtitles": "",
    }


def _render_episode_row(monkeypatch, *, season, episode, status, use_failed_downloads):
    monkeypatch.setattr(settings, "DISPLAY_SHOW_SPECIALS", True)
    monkeypatch.setattr(settings, "DOWNLOAD_URL", "")
    monkeypatch.setattr(settings, "USE_FAILED_DOWNLOADS", use_failed_downloads)
    monkeypatch.setattr(settings, "USE_SUBTITLES", False)
    monkeypatch.setattr(settings, "USE_KODI", False)
    monkeypatch.setattr(settings, "KODI_HOST", "")
    show = _display_show()
    source = _display_row(season, episode, status)
    formatted = display_show_episodes(show, [source], {f"{season}x{episode}": WANTED}, {}, {}, {}, {})
    context = default_context()
    context.update(
        {
            "continue_rows": formatted,
            "season_rows": [],
            "episode_rows": [],
            "episode_append": True,
            "sql_results": [source],
            "show": show,
            "scene": False,
            "scene_anime": False,
            "epCats": {f"{season}x{episode}": WANTED},
            "batch_count": 1,
            "batch_has_more": 0,
            "batch_next_offset": episode,
            "total_episodes": 1,
        }
    )
    jinja_pages.clear_cache()
    return jinja_pages.render_template("inc_display_show_episode_batch.html", context)


def test_episode_row_template_shows_search_actions_for_specials(monkeypatch):
    wanted_html = _render_episode_row(monkeypatch, season=0, episode=11, status=WANTED, use_failed_downloads=True)
    assert "searchEpisode?show=42&amp;season=0&amp;episode=11" in wanted_html
    assert "manual_search_show_releases?show=42&amp;season=0&amp;episode=11" in wanted_html
    assert "retryEpisode?show=" not in wanted_html

    downloaded = Quality.compositeStatus(DOWNLOADED, Quality.HDTV)
    retry_html = _render_episode_row(monkeypatch, season=0, episode=5, status=downloaded, use_failed_downloads=True)
    assert "retryEpisode?show=42&amp;season=0&amp;episode=5" in retry_html
    assert "manual_search_show_releases?show=42&amp;season=0&amp;episode=5" in retry_html


def test_episode_is_special_accepts_integer_zero():
    assert _episode_is_special(_episode(season=0))
    assert not _episode_is_special(_episode(season=1, episode=1))


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["Death in Paradise"])
def test_special_episode_search_string_is_s00exx(_names):
    provider = GenericProvider("test")
    strings = provider.get_episode_search_strings(_episode())[0]["Episode"]
    assert strings == {"Death in Paradise S00E11"}


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["Death in Paradise"])
def test_regular_episode_search_string_stays_sxxexx(_names):
    provider = GenericProvider("test")
    strings = provider.get_episode_search_strings(_episode(season=1, episode=2))[0]["Episode"]
    assert strings == {"Death in Paradise S01E02"}


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["Death in Paradise"])
def test_air_by_date_special_uses_s00exx_not_airdate(_names):
    provider = GenericProvider("test")
    episode = _episode(show=_show(air_by_date=True))
    strings = provider.get_episode_search_strings(episode)[0]["Episode"]
    assert strings == {"Death in Paradise S00E11"}
    assert not any("2026" in item for item in strings)


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["Death in Paradise"])
def test_air_by_date_regular_episode_still_uses_airdate(_names):
    provider = GenericProvider("test")
    episode = _episode(season=1, episode=2, show=_show(air_by_date=True), airdate=datetime.date(2026, 1, 8))
    strings = provider.get_episode_search_strings(episode)[0]["Episode"]
    assert strings == {"Death in Paradise 2026 01 08"}


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["Death in Paradise"])
def test_absolute_anime_special_uses_s00exx(_names):
    provider = GenericProvider("test")
    episode = _episode(show=_show(anime=ANIME_ABSOLUTE, is_anime=True), scene_absolute_number=99)
    strings = provider.get_episode_search_strings(episode)[0]["Episode"]
    assert strings == {"Death in Paradise S00E11"}
    assert not any("099" in item or item.endswith(" 99") for item in strings)


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["Death in Paradise"])
def test_absolute_anime_regular_episode_still_uses_absolute(_names):
    provider = GenericProvider("test")
    episode = _episode(season=2, episode=3, show=_show(anime=ANIME_ABSOLUTE, is_anime=True), scene_absolute_number=265)
    strings = provider.get_episode_search_strings(episode)[0]["Episode"]
    assert any("265" in item for item in strings)
    assert not any("S02E03" in item for item in strings)


def test_get_episode_accepts_season_zero_query_and_integer():
    show = MagicMock()
    episode = _episode()
    show.get_episode.return_value = episode

    with patch("sickchill.views.home.Show.find", return_value=show):
        found, error = Home._getEpisode("123", "0", "11")
        assert found is episode
        assert error == ""
        show.get_episode.assert_called_with("0", "11")

        found, error = Home._getEpisode("123", 0, 11)
        assert found is episode
        assert error == ""
        show.get_episode.assert_called_with(0, 11)


def _home_handler(arguments):
    handler = Home.__new__(Home)
    handler.get_query_argument = lambda name, default=None: arguments.get(name, default)
    return handler


def test_search_episode_queues_season_zero_manual_search():
    episode = _episode()
    episode.show = SimpleNamespace(indexerid=123)
    search_q = MagicMock()
    search_q.currentItem = None
    search_q.queue_head_kind.return_value = None
    search_q.queue_length.return_value = 1
    search_q.add_item.side_effect = lambda item, front=False: item

    handler = _home_handler({"show": "123", "season": "0", "episode": "11"})
    with (
        patch.object(Home, "_getEpisode", return_value=(episode, "")),
        patch("sickchill.views.home.settings.searchQueueScheduler") as scheduler,
    ):
        scheduler.action = search_q
        payload = json.loads(handler.searchEpisode())

    assert payload["result"] == "success"
    queued = search_q.add_item.call_args.args[0]
    assert isinstance(queued, ManualSearchQueueItem)
    assert queued.segment is episode
    assert queued.segment.season == 0
    assert queued.segment.episode == 11


def test_retry_episode_queues_season_zero_failed_search():
    episode = _episode()
    episode.show = SimpleNamespace(indexerid=123)
    search_q = MagicMock()
    search_q.currentItem = None
    search_q.queue_head_kind.return_value = None
    search_q.queue_length.return_value = 1
    search_q.add_item.side_effect = lambda item, front=False: item

    handler = _home_handler({"show": "123", "season": "0", "episode": "11"})
    with (
        patch.object(Home, "_getEpisode", return_value=(episode, "")),
        patch("sickchill.views.home.settings.searchQueueScheduler") as scheduler,
    ):
        scheduler.action = search_q
        payload = json.loads(handler.retryEpisode())

    assert payload["result"] == "success"
    queued = search_q.add_item.call_args.args[0]
    assert isinstance(queued, FailedQueueItem)
    assert queued.segment == [episode]
    assert queued.segment[0].season == 0


def test_bjshare_absolute_special_strips_complete_sxxexx_token():
    assert search_query("One Piece S00E11", absolute=True) == "One Piece"
    assert "S00E" not in search_query("One Piece S00E11", absolute=True)
    # Scene-numbered specials can be S01E11 even though the indexer season is 0.
    assert search_query("One Piece S01E11", absolute=True) == "One Piece"
    assert "S01E" not in search_query("One Piece S01E11", absolute=True)
    assert search_query("One Piece 836", absolute=True) == "One Piece"
    assert search_query("One Piece 0836", absolute=True) == "One Piece"
    assert search_query("Death in Paradise S01E02", absolute=False) == "Death in Paradise"


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["One Piece"])
def test_absolute_show_special_search_string_uses_scene_sxxexx(_names):
    provider = GenericProvider("test")
    episode = _episode(
        season=0,
        episode=11,
        show=_show(name="One Piece", anime=ANIME_ABSOLUTE, is_anime=True),
        scene_season=1,
        scene_episode=11,
        scene_absolute_number=11,
    )
    strings = provider.get_episode_search_strings(episode)[0]["Episode"]
    assert strings == {"One Piece S01E11"}
    assert search_query(next(iter(strings)), absolute=True) == "One Piece"


@patch("sickchill.providers.GenericProvider.all_possible_show_names", return_value=["One Piece"])
def test_absolute_show_regular_episode_search_string_stays_numeric(_names):
    provider = GenericProvider("test")
    episode = _episode(
        season=2,
        episode=3,
        show=_show(name="One Piece", anime=ANIME_ABSOLUTE, is_anime=True),
        scene_season=2,
        scene_episode=3,
        scene_absolute_number=265,
    )
    strings = provider.get_episode_search_strings(episode)[0]["Episode"]
    assert any(item.endswith(("265", "0265")) for item in strings)
    assert not any("S02E03" in item for item in strings)
    for item in strings:
        assert search_query(item, absolute=True) == "One Piece"


def _structured_show(**overrides):
    values = {
        "air_by_date": False,
        "sports": False,
        "is_anime": False,
        "anime": ANIME_NONE,
        "indexerid": 12345,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _newznab_params(show, episode, mode="Episode"):
    provider = NewznabProvider("test", "https://nzb.example/", key="0")
    settings.CPU_PRESET = "NORMAL"
    provider._caps = True
    provider.use_tv_search = True
    provider.cap_tv_search = "tvdbid,season,ep,q"
    provider.show = show
    provider.current_episode_object = episode
    captured = {}

    def fake_get_url(url, params=None, **kwargs):
        captured["params"] = params
        return "<rss><channel></channel></rss>"

    with (
        patch.object(provider, "_check_auth", return_value=True),
        patch.object(provider, "get_url", side_effect=fake_get_url),
        patch("sickchill.providers.newznab.time.sleep"),
    ):
        provider.search({mode: ["Death in Paradise S00E11"]})
    return captured["params"]


def test_newznab_episode_special_uses_scene_season_episode_params():
    episode = _episode(scene_season=0, scene_episode=11)
    params = _newznab_params(_structured_show(), episode)
    assert params["season"] == 0
    assert params["ep"] == 11


def test_newznab_air_by_date_special_sends_season_episode_and_keeps_airdate():
    episode = _episode(show=_show(air_by_date=True), scene_season=0, scene_episode=11)
    params = _newznab_params(_structured_show(air_by_date=True), episode)
    assert params["q"] == "2026-12-25"
    assert params["season"] == 0
    assert params["ep"] == 11


def test_newznab_anime_special_uses_scene_season_episode_not_absolute():
    episode = _episode(show=_show(anime=ANIME_ABSOLUTE, is_anime=True), absolute_number=0, scene_absolute_number=0)
    params = _newznab_params(_structured_show(is_anime=True, anime=ANIME_ABSOLUTE), episode)
    assert params["season"] == 0
    assert params["ep"] == 11


def test_newznab_regular_air_by_date_episode_keeps_airdate_only():
    episode = _episode(season=1, episode=2, show=_show(air_by_date=True), airdate=datetime.date(2026, 1, 8))
    params = _newznab_params(_structured_show(air_by_date=True), episode)
    assert params["q"] == "2026-01-08"
    assert "season" not in params
    assert "ep" not in params


def test_newznab_season_mode_special_keeps_existing_season_behaviour():
    episode = _episode()
    params = _newznab_params(_structured_show(), episode, mode="Season")
    assert params["season"] == 0
    assert "ep" not in params


def _jackett_params(show, episode, mode="Episode"):
    provider = JackettProvider()
    settings.CPU_PRESET = "NORMAL"
    provider.custom_url = "http://127.0.0.1:9117"
    provider.api_key = "test-key"
    provider.indexer = "thepiratebay"
    provider.use_tv_search = True
    provider.cap_tv_search = "q,tvdbid,season,ep"
    provider._caps = True
    provider.show = show
    provider.current_episode_object = episode
    captured = {}

    def fake_get_url(url, params=None, **kwargs):
        captured["params"] = params
        return "<rss><channel></channel></rss>"

    with (
        patch.object(provider, "get_url", side_effect=fake_get_url),
        patch("sickchill.providers.jackett.time.sleep"),
        patch.object(JackettProvider, "_url_allows_apikey_transport", return_value=True),
    ):
        provider.search({mode: ["Death in Paradise S00E11"]})
    return captured["params"]


def test_jackett_episode_special_uses_scene_season_episode_params():
    episode = _episode()
    params = _jackett_params(_structured_show(), episode)
    assert params["season"] == 0
    assert params["ep"] == 11


def test_jackett_air_by_date_special_sends_season_episode_and_keeps_airdate():
    episode = _episode(show=_show(air_by_date=True))
    params = _jackett_params(_structured_show(air_by_date=True), episode)
    assert params["q"] == "2026-12-25"
    assert params["season"] == 0
    assert params["ep"] == 11


def test_jackett_anime_special_uses_scene_season_episode_not_absolute():
    episode = _episode(absolute_number=99)
    params = _jackett_params(_structured_show(is_anime=True), episode)
    assert params["season"] == 0
    assert params["ep"] == 11


def test_jackett_regular_anime_episode_still_uses_absolute():
    episode = _episode(season=2, episode=3, absolute_number=265)
    params = _jackett_params(_structured_show(is_anime=True), episode)
    assert params["ep"] == 265
    assert "season" not in params


def test_jackett_season_mode_air_by_date_keeps_airdate_without_episode_param():
    episode = _episode(season=1, episode=2, airdate=datetime.date(2024, 6, 15))
    params = _jackett_params(_structured_show(air_by_date=True), episode, mode="Season")
    assert params["q"] == "2024-06-15"
    assert "ep" not in params
