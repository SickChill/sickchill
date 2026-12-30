"""Specials (season 0) keep the same search/retry actions and S00Exx strings."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sickchill.common import ANIME_ABSOLUTE, ANIME_NONE
from sickchill.providers.GenericProvider import GenericProvider, _episode_is_special
from sickchill.search.search_queue import FailedQueueItem, ManualSearchQueueItem
from sickchill.views.home import Home

TEMPLATE = Path(__file__).resolve().parents[1] / "sickchill" / "gui" / "slick" / "views" / "inc_display_show_episode_row.html"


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


def test_episode_row_template_shows_search_actions_for_specials():
    html = TEMPLATE.read_text(encoding="utf-8")
    search_cell = html.split('class="col-search"', 1)[1]
    assert 'int(epResult["season"]) != 0") %}{% if py("displayShow.html", "(int(epResult["status"])' not in html
    assert "searchEpisode?show=" in search_cell
    assert "retryEpisode?show=" in search_cell
    assert "manual_search_show_releases?show=" in search_cell
    assert 'season={{ out("displayShow.html", "epResult[\\"season\\"]"' in search_cell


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
