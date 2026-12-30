import datetime
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sickchill import common, db, settings
from sickchill.helper.network_timezones import sc_today
from sickchill.providers.GenericProvider import GenericProvider
from sickchill.search.dailysearcher import DailySearcher
from sickchill.search.search import (
    _merge_ranked_candidates,
    _ranked_results,
    _submission_candidates,
    is_final_result,
    pick_best_result,
    search_for_needed_episodes,
    search_providers,
    snatch_episode,
    wanted_episodes,
)
from sickchill.search.search_queue import BacklogQueueItem, DailySearchQueueItem, FailedQueueItem, ManualSearchQueueItem
from sickchill.search.searchBacklog import BacklogSearcher
from sickchill.search.tvcache import TVCache
from sickchill.tv import TVEpisode, TVShow
from tests import conftest


def _episode(number, season=1):
    episode = MagicMock()
    episode.episode = number
    episode.season = season
    episode.scene_season = season
    return episode


def _provider(search_mode="season", search_fallback=False):
    provider = MagicMock()
    provider.name = "FakeProvider"
    provider.is_active = True
    provider.can_backlog = True
    provider.enable_backlog = True
    provider.anime_only = False
    provider.search_mode = search_mode
    provider.search_fallback = search_fallback
    provider.cache.update_cache = MagicMock()
    return provider


def _show():
    show = MagicMock()
    show.name = "Test Show"
    show.is_anime = False
    return show


class SearchFallbackTests(unittest.TestCase):
    def _run(self, provider, manual=False):
        episodes = [_episode(1), _episode(2)]
        with patch("sickchill.providers.sorted_provider_list", return_value=[provider]):
            search_providers(_show(), episodes, manual=manual)
        return [call.args[2] for call in provider.find_search_results.call_args_list]

    def test_season_fallback_on_switches_to_episode_when_no_pack(self):
        provider = _provider(search_mode="season", search_fallback=True)
        provider.find_search_results.return_value = {}
        self.assertEqual(self._run(provider), ["season", "episode"])

    def test_season_fallback_off_stays_on_season_when_no_pack(self):
        provider = _provider(search_mode="season", search_fallback=False)
        provider.find_search_results.return_value = {}
        self.assertEqual(self._run(provider), ["season"])

    def test_season_fallback_on_switches_when_only_episode_cache_hits(self):
        provider = _provider(search_mode="season", search_fallback=True)

        def fake_find(_show, _episodes, search_mode, *_args):
            if search_mode == "season":
                return {1: [MagicMock(quality=1)]}
            return {}

        provider.find_search_results.side_effect = fake_find
        with patch("sickchill.search.search._ranked_results", return_value=[]):
            self.assertEqual(self._run(provider), ["season", "episode"])

    def test_season_fallback_off_does_not_switch_when_only_episode_cache_hits(self):
        provider = _provider(search_mode="season", search_fallback=False)
        provider.find_search_results.return_value = {1: [MagicMock(quality=1)]}
        with patch("sickchill.search.search._ranked_results", return_value=[]):
            self.assertEqual(self._run(provider), ["season"])

    def test_season_fallback_on_does_not_switch_when_pack_found(self):
        provider = _provider(search_mode="season", search_fallback=True)
        pack = MagicMock()
        pack.quality = 1
        provider.find_search_results.return_value = {common.SEASON_RESULT: [pack]}
        with (
            patch("sickchill.search.search._ranked_results", return_value=[pack]),
            patch("sickchill.search.search.pick_best_result", return_value=None),
        ):
            self.assertEqual(self._run(provider), ["season"])

    def test_season_fallback_on_switches_when_pack_not_selectable(self):
        provider = _provider(search_mode="season", search_fallback=True)
        pack = MagicMock()
        pack.quality = 1
        provider.find_search_results.return_value = {common.SEASON_RESULT: [pack]}
        with patch("sickchill.search.search._ranked_results", return_value=[]):
            self.assertEqual(self._run(provider), ["season", "episode"])

    def test_episode_fallback_on_switches_to_season_when_empty(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.find_search_results.return_value = {}
        self.assertEqual(self._run(provider), ["episode", "season"])

    def test_episode_fallback_off_stays_on_episode_when_empty(self):
        provider = _provider(search_mode="episode", search_fallback=False)
        provider.find_search_results.return_value = {}
        self.assertEqual(self._run(provider), ["episode"])

    def test_episode_fallback_on_switches_when_only_some_episodes_found(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.find_search_results.return_value = {1: [MagicMock(quality=1)]}
        with patch("sickchill.search.search._ranked_results", return_value=[]):
            self.assertEqual(self._run(provider), ["episode", "season"])

    def test_episode_fallback_on_does_not_switch_when_all_episodes_found(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        first = MagicMock(quality=1)
        first.episodes = [_episode(1)]
        second = MagicMock(quality=1)
        second.episodes = [_episode(2)]
        provider.find_search_results.return_value = {1: [first], 2: [second]}
        with patch("sickchill.search.search._ranked_results", side_effect=lambda results, _show: list(results or [])):
            self.assertEqual(self._run(provider), ["episode"])

    def test_episode_fallback_on_switches_when_results_are_not_selectable(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.find_search_results.return_value = {1: [MagicMock(quality=1)], 2: [MagicMock(quality=1)]}
        with patch("sickchill.search.search._ranked_results", return_value=[]):
            self.assertEqual(self._run(provider), ["episode", "season"])

    def test_episode_fallback_on_manual_does_not_switch_to_season(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.find_search_results.return_value = {}
        self.assertEqual(self._run(provider, manual=True), ["episode"])

    def test_season_mode_manual_searches_that_episode(self):
        provider = _provider(search_mode="season", search_fallback=False)
        provider.find_search_results.return_value = {}
        self.assertEqual(self._run(provider, manual=True), ["episode"])

    def test_season_mode_manual_with_fallback_stays_on_episode(self):
        provider = _provider(search_mode="season", search_fallback=True)
        provider.find_search_results.return_value = {}
        self.assertEqual(self._run(provider, manual=True), ["episode"])

    def test_daily_search_does_not_use_search_mode_or_fallback(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.enable_daily = True
        provider.can_daily = True
        provider.search_rss.return_value = {}

        show = _show()
        show.paused = False
        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch("sickchill.search.search.settings.show_list", [show]),
            patch("sickchill.search.search.settings.RANDOMIZE_PROVIDERS", False),
            patch("sickchill.search.search.wanted_episodes", return_value=[_episode(1)]),
        ):
            search_for_needed_episodes()

        provider.search_rss.assert_called()
        provider.find_search_results.assert_not_called()
        provider.find_propers.assert_not_called()

    def test_daily_search_processes_cached_propers_when_enabled(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.enable_daily = True
        provider.can_daily = True
        provider.search_rss.return_value = {}

        show = _show()
        show.paused = False
        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch("sickchill.search.search.settings.show_list", [show]),
            patch("sickchill.search.search.settings.RANDOMIZE_PROVIDERS", False),
            patch("sickchill.search.search.settings.DOWNLOAD_PROPERS", True),
            patch("sickchill.search.search.wanted_episodes", return_value=[_episode(1)]),
            patch("sickchill.search.properFinder.ProperFinder") as finder_cls,
        ):
            search_for_needed_episodes()

        finder_cls.return_value.process_cached_propers.assert_called_once_with([provider])
        provider.find_propers.assert_not_called()

    def test_daily_search_skips_cached_propers_when_disabled(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.enable_daily = True
        provider.can_daily = True
        provider.search_rss.return_value = {}

        show = _show()
        show.paused = False
        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch("sickchill.search.search.settings.show_list", [show]),
            patch("sickchill.search.search.settings.RANDOMIZE_PROVIDERS", False),
            patch("sickchill.search.search.settings.DOWNLOAD_PROPERS", False),
            patch("sickchill.search.search.wanted_episodes", return_value=[_episode(1)]),
            patch("sickchill.search.properFinder.ProperFinder") as finder_cls,
        ):
            search_for_needed_episodes()

        finder_cls.assert_not_called()
        provider.find_propers.assert_not_called()

    def test_daily_search_processes_cached_propers_with_no_wanted_episodes(self):
        provider = _provider(search_mode="episode", search_fallback=True)
        provider.enable_daily = True
        provider.can_daily = True

        show = _show()
        show.paused = False
        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch("sickchill.search.search.settings.show_list", [show]),
            patch("sickchill.search.search.settings.RANDOMIZE_PROVIDERS", False),
            patch("sickchill.search.search.settings.DOWNLOAD_PROPERS", True),
            patch("sickchill.search.search.wanted_episodes", return_value=[]),
            patch("sickchill.search.properFinder.ProperFinder") as finder_cls,
        ):
            search_for_needed_episodes()

        provider.cache.update_cache.assert_not_called()
        provider.search_rss.assert_not_called()
        finder_cls.return_value.process_cached_propers.assert_called_once_with([provider])
        provider.find_propers.assert_not_called()


class CacheListQualityFilterTests(unittest.TestCase):
    def test_manual_list_search_keeps_every_cached_quality(self):
        cache = TVCache(GenericProvider("QualityFilter"))
        episode = MagicMock()
        episode.show.indexerid = 7
        episode.season = 1
        episode.episode = 3
        episode.wantedQuality = [16]

        with (
            patch.object(cache, "get_db") as get_db,
            patch.object(cache, "_shows_by_indexer", return_value=({}, set())),
            patch.object(cache, "set_last_search"),
        ):
            get_db.return_value.mass_action.return_value = []
            cache.find_needed_episodes([episode], manual_search=True)
            manual_sql = get_db.return_value.mass_action.call_args[0][0][0][0]
            get_db.return_value.mass_action.reset_mock()
            cache.find_needed_episodes([episode], manual_search=False)
            daily_sql = get_db.return_value.mass_action.call_args[0][0][0][0]

        self.assertNotIn("quality IN", manual_sql)
        self.assertIn("quality IN (16)", daily_sql)


class CacheReleaseCollapseTests(unittest.TestCase):
    def test_collapse_keeps_newest_url_for_one_release(self):
        older = {
            "provider": "jackett",
            "indexerid": 7,
            "season": 8,
            "episodes": "|26|",
            "name": "Paw.Patrol.S08E26.WEBRip.x264-PHOENiX",
            "url": "http://192.168.1.34:9117/dl/1337x/?path=old",
            "time": 10,
            "seeders": 50,
        }
        newer = dict(older)
        newer["url"] = "http://192.168.1.34:9117/dl/1337x/?path=new"
        newer["time"] = 20
        newer["seeders"] = 1
        other_episode = dict(older)
        other_episode["name"] = "Paw.Patrol.S08E25.WEBRip.x264-PHOENiX"
        other_episode["episodes"] = "|25|"
        other_episode["url"] = "http://192.168.1.34:9117/dl/1337x/?path=e25"
        other_episode["time"] = 5

        kept = TVCache._collapse_cache_rows([older, newer, other_episode, dict(newer)])
        self.assertCountEqual(
            [row["url"] for row in kept],
            [
                "http://192.168.1.34:9117/dl/1337x/?path=new",
                "http://192.168.1.34:9117/dl/1337x/?path=e25",
            ],
        )

    def test_collapse_prefers_later_write_when_time_matches(self):
        older = {
            "provider": "jackett",
            "indexerid": "7",
            "season": "8",
            "episodes": "|26|",
            "name": "Same.Release",
            "url": "http://example/older",
            "time": 20,
            "seeders": 9,
            "rowid": 1,
        }
        newer = dict(older)
        newer["url"] = "http://example/newer"
        newer["indexerid"] = 7
        newer["season"] = 8
        newer["seeders"] = 1
        newer["rowid"] = 5

        kept = TVCache._collapse_cache_rows([older, newer])
        self.assertEqual([row["url"] for row in kept], ["http://example/newer"])

    def test_collapse_later_input_wins_when_rowid_is_missing(self):
        older = {
            "provider": "jackett",
            "indexerid": 7,
            "season": 8,
            "episodes": "|26|",
            "name": "Same.Release",
            "url": "http://example/older",
            "time": 20,
            "seeders": 9,
        }
        newer = dict(older)
        newer["url"] = "http://example/newer"
        newer["seeders"] = 1

        kept = TVCache._collapse_cache_rows([older, newer])
        self.assertEqual([row["url"] for row in kept], ["http://example/newer"])


class LiveReleaseUrlTests(unittest.TestCase):
    def test_fresh_url_stays_selectable_when_cache_has_the_same_release(self):
        stale = SimpleNamespace(name="Show.S01E01", url="http://jackett/old")
        fresh = SimpleNamespace(name="Show.S01E01", url="http://jackett/new")
        other = SimpleNamespace(name="Show.S01E02", url="http://jackett/e2")
        cache_list = [({"name": "Show.S01E01", "url": "http://jackett/new"}, {"url": "http://jackett/new"})]

        kept = GenericProvider._drop_stale_cached_urls({1: [stale, fresh], 2: [other]}, cache_list)

        self.assertEqual([item.url for item in kept[1]], ["http://jackett/new"])
        self.assertEqual([item.url for item in kept[2]], ["http://jackett/e2"])

    def test_stale_url_stays_when_the_live_result_was_not_accepted(self):
        stale = SimpleNamespace(name="Show.S01E01", url="http://jackett/old")
        cache_list = [({"name": "Show.S01E01", "url": "http://jackett/new"}, {"url": "http://jackett/new"})]

        kept = GenericProvider._drop_stale_cached_urls({1: [stale]}, cache_list)

        self.assertEqual([item.url for item in kept[1]], ["http://jackett/old"])

    def test_multi_episode_live_url_covers_the_cached_first_episode(self):
        stale = SimpleNamespace(name="Show.S01E01E02", url="http://jackett/old")
        fresh = SimpleNamespace(name="Show.S01E01E02", url="http://jackett/new")
        cache_list = [({"name": "Show.S01E01E02", "url": "http://jackett/new"}, {"url": "http://jackett/new"})]

        kept = GenericProvider._drop_stale_cached_urls({1: [stale], common.MULTI_EP_RESULT: [fresh]}, cache_list)

        self.assertEqual([item.url for item in kept[1]], [])
        self.assertEqual([item.url for item in kept[common.MULTI_EP_RESULT]], ["http://jackett/new"])


class CacheEpisodeLookupTests(unittest.TestCase):
    def test_lookup_matches_each_requested_episode(self):
        cache = TVCache(GenericProvider("Lookup"))
        show = MagicMock()
        show.indexerid = 7
        show.is_anime = False
        catalog = {}

        def get_episode(season, episode, *args, **kwargs):
            key = (int(season), int(episode))
            if key not in catalog:
                item = MagicMock()
                item.season = key[0]
                item.episode = key[1]
                item.show = show
                catalog[key] = item
            return catalog[key]

        show.get_episode.side_effect = get_episode
        show.want_episode.return_value = True
        show.load_episode_statuses.side_effect = lambda pairs: {(int(season), int(number)): 3 for season, number in pairs}
        cache.provider.get_result = lambda episodes, url: SimpleNamespace(episodes=list(episodes), url=url)

        rows = [
            self._row(cache, "zero", "http://example/0", "|0|"),
            self._row(cache, "one", "http://example/1", "|1|"),
            self._row(cache, "pack", "http://example/pack", "|0|1|2|"),
        ]

        def select(_sql, params):
            token = params[3].strip("%")
            return [row for row in rows if token in row["episodes"] and int(row["season"]) == int(params[2])]

        db = MagicMock()
        db.select.side_effect = select
        db.mass_action.side_effect = lambda queries, fetchall=True: [select(sql, params) for sql, params in queries]

        episode0 = show.get_episode(1, 0)
        episode1 = show.get_episode(1, 1)
        episode2 = show.get_episode(1, 2)

        with (
            patch.object(cache, "get_db", return_value=db),
            patch.object(cache, "_shows_by_indexer", return_value=({7: show}, set())),
            patch.object(cache, "set_last_search"),
            patch("sickchill.search.tvcache.show_name_helpers.filter_bad_releases", return_value=True),
        ):
            by_zero = cache.find_needed_episodes([episode0])
            by_one = cache.find_needed_episodes([episode1])
            with self.assertLogs("sickchill", level="INFO") as logged:
                by_pack = cache.find_needed_episodes([episode0, episode1, episode2])
            cached_for_one = cache.search_cache(episode1)

        self.assertCountEqual([item.name for item in by_zero[episode0]], ["zero", "pack"])
        self.assertNotIn(episode1, by_zero)
        self.assertCountEqual([item.name for item in by_one[episode1]], ["one", "pack"])
        self.assertNotIn(episode0, by_one)
        self.assertCountEqual([item.name for item in by_pack[episode0]], ["zero", "pack"])
        self.assertCountEqual([item.name for item in by_pack[episode1]], ["one", "pack"])
        self.assertCountEqual([item.name for item in by_pack[episode2]], ["pack"])
        self.assertCountEqual([item.name for item in cached_for_one], ["one", "pack"])
        self.assertCountEqual(
            logged.output,
            [
                "INFO:sickchill:Found result zero at http://example/0",
                "INFO:sickchill:Found result one at http://example/1",
                "INFO:sickchill:Found result pack at http://example/pack",
            ],
        )

    @staticmethod
    def _row(cache, name, url, episodes):
        return {
            "provider": cache.provider_id,
            "indexerid": 7,
            "season": 1,
            "episodes": episodes,
            "name": name,
            "url": url,
            "time": 10,
            "seeders": 1,
            "quality": 4,
            "release_group": "G",
            "version": 1,
        }


class DailyReleaseSubmissionTests(unittest.TestCase):
    def test_cached_two_episode_release_is_submitted_once(self):
        cache = TVCache(GenericProvider("DailyPack"))
        show = MagicMock()
        show.indexerid = 7
        show.paused = False
        show.is_anime = False
        catalog = {}

        class Episode(object):
            def __init__(self, season, number):
                self.season = season
                self.episode = number
                self.show = show
                self.wantedQuality = [4]

        def get_episode(season, episode, *args, **kwargs):
            key = (int(season), int(episode))
            if key not in catalog:
                catalog[key] = Episode(key[0], key[1])
            return catalog[key]

        show.get_episode.side_effect = get_episode
        show.want_episode.return_value = True
        show.load_episode_statuses.side_effect = lambda pairs: {(int(season), int(number)): 3 for season, number in pairs}

        row = {
            "provider": cache.provider_id,
            "indexerid": 7,
            "season": 1,
            "episodes": "|1|2|",
            "name": "Show.S01E01E02",
            "url": "http://example/pack",
            "time": 10,
            "seeders": 1,
            "quality": 4,
            "release_group": "G",
            "version": 1,
        }

        def select(_sql, params):
            token = params[3].strip("%")
            return [row] if token in row["episodes"] and int(row["season"]) == int(params[2]) else []

        db = MagicMock()
        db.select.side_effect = select
        db.mass_action.side_effect = lambda queries, fetchall=True: [select(sql, params) for sql, params in queries]
        episode1 = show.get_episode(1, 1)
        episode2 = show.get_episode(1, 2)
        provider = _provider()
        provider.enable_daily = True
        provider.can_daily = True
        provider.search_rss.side_effect = lambda episodes: cache.find_needed_episodes(episodes)

        with (
            patch.object(cache, "get_db", return_value=db),
            patch.object(cache, "_shows_by_indexer", return_value=({7: show}, set())),
            patch.object(cache, "set_last_search"),
            patch("sickchill.search.tvcache.show_name_helpers.filter_bad_releases", return_value=True),
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch("sickchill.search.search.settings.show_list", [show]),
            patch("sickchill.search.search.settings.RANDOMIZE_PROVIDERS", False),
            patch("sickchill.search.search.settings.DOWNLOAD_PROPERS", False),
            patch("sickchill.search.search.wanted_episodes", return_value=[episode1, episode2]),
            patch("sickchill.search.search._ranked_results", side_effect=lambda results, _show: list(results)),
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
            patch("sickchill.search.search_queue.search.snatch_episode", return_value=True) as snatch,
        ):
            selected = search_for_needed_episodes()
            DailySearchQueueItem().run()

        self.assertEqual([result.url for result in selected], ["http://example/pack"])
        self.assertCountEqual([episode.episode for episode in selected[0].episodes], [1, 2])
        self.assertEqual(snatch.call_count, 1)
        submitted = snatch.call_args.args[0]
        self.assertEqual(submitted.url, "http://example/pack")
        self.assertCountEqual([episode.episode for episode in submitted.episodes], [1, 2])

    def test_daily_search_tries_the_next_nzb_when_the_first_is_rejected(self):
        class Episode(object):
            pass

        episode = Episode()
        episode.episode = 1
        dead = SimpleNamespace(url="http://indexer/dead", name="Show.S01E01", provider=SimpleNamespace(name="Indexer"), episodes=[episode])
        good = SimpleNamespace(url="http://indexer/good", name="Show.S01E01.PROPER", provider=SimpleNamespace(name="Indexer"), episodes=[episode])

        def snatch(result, end_status=None):
            return result.url == "http://indexer/good"

        with (
            patch("sickchill.search.search_queue.search.search_for_needed_episodes", return_value=[dead, good]),
            patch("sickchill.search.search_queue.search.snatch_episode", side_effect=snatch) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item = DailySearchQueueItem()
            item.run()

        self.assertEqual([call.args[0].url for call in snatched.call_args_list], ["http://indexer/dead", "http://indexer/good"])
        self.assertTrue(item.success)

    def test_manual_search_tries_the_alternate_when_the_first_is_rejected(self):
        episode = SimpleNamespace(pretty_name="Show S01E01")
        good = SimpleNamespace(url="http://indexer/good", name="Show.S01E01.PROPER", provider=SimpleNamespace(name="Indexer"))
        dead = SimpleNamespace(url="http://indexer/dead", name="Show.S01E01", provider=SimpleNamespace(name="Indexer"), alternatives=[good])
        item = ManualSearchQueueItem(MagicMock(), episode)

        def snatch(result, end_status=None):
            return result.url == "http://indexer/good"

        with (
            patch("sickchill.search.search_queue.search.search_providers", return_value=[dead]),
            patch("sickchill.search.search_queue.search.snatch_episode", side_effect=snatch) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        self.assertEqual([call.args[0].url for call in snatched.call_args_list], ["http://indexer/dead", "http://indexer/good"])
        self.assertTrue(item.success)

    def test_failed_search_tries_the_alternate_then_stops(self):
        episode = SimpleNamespace(pretty_name="Show S01E01")
        later = SimpleNamespace(url="http://indexer/later", name="later", provider=SimpleNamespace(name="Indexer"))
        good = SimpleNamespace(url="http://indexer/good", name="good", provider=SimpleNamespace(name="Indexer"))
        dead = SimpleNamespace(
            url="http://indexer/dead",
            name="dead",
            provider=SimpleNamespace(name="Indexer"),
            alternatives=[good, later],
        )
        other = SimpleNamespace(url="http://indexer/other", name="other", provider=SimpleNamespace(name="Indexer"))
        item = FailedQueueItem(MagicMock(), [episode])

        def snatch(result, end_status=None):
            return result.url in {"http://indexer/good", "http://indexer/other"}

        with (
            patch("sickchill.search.search_queue.History"),
            patch("sickchill.search.search_queue.search.search_providers", return_value=[dead, other]),
            patch("sickchill.search.search_queue.search.snatch_episode", side_effect=snatch) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        self.assertEqual(
            [call.args[0].url for call in snatched.call_args_list],
            ["http://indexer/dead", "http://indexer/good", "http://indexer/other"],
        )

    def test_failed_search_does_not_retry_a_skipped_episode(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode = SimpleNamespace(pretty_name="Show S01E01", status=common.SKIPPED, season=1, episode=1, show=show)
        item = FailedQueueItem(show, [episode])

        with (
            patch("sickchill.search.search_queue.History") as history,
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers") as providers,
            patch("sickchill.search.search_queue.search.snatch_episode") as snatched,
        ):
            item.run()

        history.return_value.mark_failed.assert_not_called()
        providers.assert_not_called()
        snatched.assert_not_called()

    def test_failed_search_still_retries_an_archived_episode(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode = SimpleNamespace(pretty_name="Show S01E01", status=common.ARCHIVED, season=1, episode=1, show=show)
        item = FailedQueueItem(show, [episode])

        with (
            patch("sickchill.search.search_queue.History") as history,
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", return_value=None) as providers,
        ):
            item.run()

        history.return_value.mark_failed.assert_called_once_with(episode)
        providers.assert_called_once()

    def test_failed_search_skips_a_snatch_after_the_status_changes(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode = SimpleNamespace(pretty_name="Show S01E01", status=common.WANTED, season=1, episode=1, show=show)
        result = SimpleNamespace(
            name="Show.S01E01",
            url="http://indexer/good",
            provider=SimpleNamespace(name="Indexer"),
            episodes=[episode],
            alternatives=[],
        )
        item = FailedQueueItem(show, [episode])

        def search(*_args, **_kwargs):
            episode.status = common.SKIPPED
            return [result]

        with (
            patch("sickchill.search.search_queue.History") as history,
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", side_effect=search),
            patch("sickchill.search.search_queue.search.snatch_episode") as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        history.return_value.mark_failed.assert_called_once_with(episode)
        snatched.assert_not_called()

    def test_backlog_search_uses_the_saved_status(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        item = BacklogQueueItem(show, [episode])

        class Connection(object):
            def select(self, *_args, **_kwargs):
                return [{"status": common.SKIPPED}]

        with (
            patch("sickchill.db.DBConnection", return_value=Connection()),
            patch("sickchill.search.search_queue.search.search_providers") as providers,
            patch("sickchill.search.search_queue.search.snatch_episode") as snatched,
        ):
            item.run()

        providers.assert_not_called()
        snatched.assert_not_called()

    def test_backlog_search_skips_a_snatch_after_the_status_changes(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        result = SimpleNamespace(name="Show.S01E01", provider=SimpleNamespace(name="Indexer"), episodes=[episode])
        item = BacklogQueueItem(show, [episode])

        def search(*_args, **_kwargs):
            episode.status = common.IGNORED
            return [result]

        with (
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", side_effect=search),
            patch("sickchill.search.search_queue.search.snatch_episode") as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        snatched.assert_not_called()

    def test_backlog_search_tries_the_next_alternative_when_the_first_snatch_fails(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        first = SimpleNamespace(name="Show.S01E01.1080p", provider=SimpleNamespace(name="Indexer"), episodes=[episode], url="http://first")
        second = SimpleNamespace(name="Show.S01E01.720p", provider=SimpleNamespace(name="Indexer"), episodes=[episode], url="http://second")
        first.alternatives = [second]
        item = BacklogQueueItem(show, [episode])

        with (
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", return_value=[first]),
            patch("sickchill.search.search_queue.search.snatch_episode", side_effect=[False, True]) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        self.assertEqual([call.args[0].url for call in snatched.call_args_list], ["http://first", "http://second"])

    def test_backlog_search_stops_alternatives_after_the_episode_is_skipped(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        first = SimpleNamespace(name="Show.S01E01.1080p", provider=SimpleNamespace(name="Indexer"), episodes=[episode], url="http://first")
        second = SimpleNamespace(name="Show.S01E01.720p", provider=SimpleNamespace(name="Indexer"), episodes=[episode], url="http://second")
        first.alternatives = [second]
        item = BacklogQueueItem(show, [episode])

        def snatch(candidate):
            episode.status = common.SKIPPED
            return False

        with (
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", return_value=[first]),
            patch("sickchill.search.search_queue.search.snatch_episode", side_effect=snatch) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        snatched.assert_called_once()
        self.assertEqual(snatched.call_args.args[0].url, "http://first")

    def test_backlog_search_submits_a_shared_url_once_and_keeps_every_episode(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode1 = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        episode2 = SimpleNamespace(status=common.WANTED, season=1, episode=2, show=show)
        first = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode1], url="http://multi")
        second = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode2], url="http://multi")
        item = BacklogQueueItem(show, [episode1, episode2])

        with (
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", return_value=[first, second]),
            patch("sickchill.search.search_queue.search.snatch_episode", return_value=True) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        snatched.assert_called_once()
        submitted = snatched.call_args.args[0]
        self.assertEqual(submitted.url, "http://multi")
        self.assertCountEqual(submitted.episodes, [episode1, episode2])

    def test_backlog_search_tries_each_uncovered_episode_alternative_after_a_shared_failure(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode1 = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        episode2 = SimpleNamespace(status=common.WANTED, season=1, episode=2, show=show)
        shared1 = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode1], url="http://multi")
        shared2 = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode2], url="http://multi")
        alt1 = SimpleNamespace(name="Show.S01E01", provider=SimpleNamespace(name="Indexer"), episodes=[episode1], url="http://alt1")
        alt2 = SimpleNamespace(name="Show.S01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode2], url="http://alt2")
        shared1.alternatives = [alt1]
        shared2.alternatives = [alt2]
        item = BacklogQueueItem(show, [episode1, episode2])

        with (
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", return_value=[shared1, shared2]),
            patch("sickchill.search.search_queue.search.snatch_episode", side_effect=[False, True, True]) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        self.assertEqual([call.args[0].url for call in snatched.call_args_list], ["http://multi", "http://alt1", "http://alt2"])

    def test_backlog_search_skips_a_shared_release_when_one_episode_is_skipped_and_tries_the_other_alternative(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode1 = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        episode2 = SimpleNamespace(status=common.WANTED, season=1, episode=2, show=show)
        shared1 = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode1], url="http://multi")
        shared2 = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode2], url="http://multi")
        alt1 = SimpleNamespace(name="Show.S01E01", provider=SimpleNamespace(name="Indexer"), episodes=[episode1], url="http://alt1")
        alt2 = SimpleNamespace(name="Show.S01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode2], url="http://alt2")
        shared1.alternatives = [alt1]
        shared2.alternatives = [alt2]
        item = BacklogQueueItem(show, [episode1, episode2])

        def search(*_args, **_kwargs):
            episode1.status = common.SKIPPED
            return [shared1, shared2]

        with (
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", side_effect=search),
            patch("sickchill.search.search_queue.search.snatch_episode", return_value=True) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        self.assertEqual([call.args[0].url for call in snatched.call_args_list], ["http://alt2"])

    def test_backlog_search_does_not_try_alternatives_after_the_shared_release_succeeds(self):
        show = SimpleNamespace(indexerid=9_000_000_001, name="Show", paused=False)
        episode1 = SimpleNamespace(status=common.WANTED, season=1, episode=1, show=show)
        episode2 = SimpleNamespace(status=common.WANTED, season=1, episode=2, show=show)
        shared1 = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode1], url="http://multi")
        shared2 = SimpleNamespace(name="Show.S01E01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode2], url="http://multi")
        alt1 = SimpleNamespace(name="Show.S01E01", provider=SimpleNamespace(name="Indexer"), episodes=[episode1], url="http://alt1")
        alt2 = SimpleNamespace(name="Show.S01E02", provider=SimpleNamespace(name="Indexer"), episodes=[episode2], url="http://alt2")
        shared1.alternatives = [alt1]
        shared2.alternatives = [alt2]
        item = BacklogQueueItem(show, [episode1, episode2])

        with (
            patch("sickchill.db.DBConnection", side_effect=RuntimeError("no db")),
            patch("sickchill.search.search_queue.search.search_providers", return_value=[shared1, shared2]),
            patch("sickchill.search.search_queue.search.snatch_episode", return_value=True) as snatched,
            patch("sickchill.search.search_queue.settings.CPU_PRESET", "HIGH"),
            patch("sickchill.search.search_queue.time.sleep"),
        ):
            item.run()

        snatched.assert_called_once()
        self.assertEqual(snatched.call_args.args[0].url, "http://multi")


class ResultRankingTests(unittest.TestCase):
    def test_later_proper_ranks_ahead_of_the_first_copy(self):
        show = MagicMock()
        show.is_anime = False
        show.quality = common.Quality.HDTV
        first = SimpleNamespace(name="Show.HDTV", quality=common.Quality.HDTV, show=show, url="http://indexer/first")
        proper = SimpleNamespace(name="Show.PROPER.HDTV", quality=common.Quality.HDTV, show=show, url="http://indexer/proper")

        with (
            patch("sickchill.search.search.show_name_helpers.filter_bad_releases", return_value=True),
            patch("sickchill.search.search.show_name_helpers.has_preferred_words", return_value=False),
            patch("sickchill.search.search.settings.USE_FAILED_DOWNLOADS", False),
            patch("sickchill.search.search.History") as history,
        ):
            history.return_value.is_dead_url.return_value = False
            ranked = _ranked_results([first, proper], show)

        self.assertEqual([item.url for item in ranked], ["http://indexer/proper", "http://indexer/first"])

    def test_fallback_candidates_use_the_same_selection_order(self):
        show = MagicMock()
        show.is_anime = False
        show.quality = common.Quality.SDTV | common.Quality.HDTV
        standard = SimpleNamespace(name="Show.SDTV", quality=common.Quality.SDTV, show=show, url="http://indexer/sd")
        hdtv = SimpleNamespace(name="Show.HDTV", quality=common.Quality.HDTV, show=show, url="http://indexer/hd")
        proper = SimpleNamespace(name="Show.PROPER.SDTV", quality=common.Quality.SDTV, show=show, url="http://indexer/sd-proper")

        with (
            patch("sickchill.search.search.show_name_helpers.filter_bad_releases", return_value=True),
            patch("sickchill.search.search.show_name_helpers.has_preferred_words", return_value=False),
            patch("sickchill.search.search.settings.USE_FAILED_DOWNLOADS", False),
            patch("sickchill.search.search.History") as history,
        ):
            history.return_value.is_dead_url.return_value = False
            ranked = _ranked_results([standard, hdtv, proper], show)

        self.assertEqual([item.url for item in ranked], ["http://indexer/hd", "http://indexer/sd-proper", "http://indexer/sd"])

    def test_one_url_keeps_episode_coverage_from_later_ranks(self):
        class Episode(object):
            def __init__(self, number):
                self.episode = number

        episode1 = Episode(1)
        episode2 = Episode(2)
        first = SimpleNamespace(url="http://indexer/a", quality=4, episodes=[episode1], name="A")
        other = SimpleNamespace(url="http://indexer/b", quality=4, episodes=[episode2], name="B")
        later = SimpleNamespace(url="http://indexer/a", quality=4, episodes=[episode2], name="A2")
        third = SimpleNamespace(url="http://indexer/c", quality=4, episodes=[episode1], name="C")

        submitted = _submission_candidates({episode1: [first, third], episode2: [other, later]})

        self.assertEqual([item.url for item in submitted], ["http://indexer/a", "http://indexer/b", "http://indexer/c"])
        self.assertCountEqual(submitted[0].episodes, [episode1, episode2])

    def test_dead_url_is_skipped_and_the_other_copy_remains(self):
        show = MagicMock()
        show.is_anime = False
        show.quality = common.Quality.HDTV
        dead = SimpleNamespace(name="Show.HDTV", quality=common.Quality.HDTV, show=show, url="http://indexer/dead")
        good = SimpleNamespace(name="Show.HDTV", quality=common.Quality.HDTV, show=show, url="http://indexer/good")

        with (
            patch("sickchill.search.search.show_name_helpers.filter_bad_releases", return_value=True),
            patch("sickchill.search.search.show_name_helpers.has_preferred_words", return_value=False),
            patch("sickchill.search.search.settings.USE_FAILED_DOWNLOADS", False),
            patch("sickchill.search.search.History") as history,
        ):
            history.return_value.is_dead_url.side_effect = lambda url: url == "http://indexer/dead"
            ranked = _ranked_results([dead, good], show)
            picked = pick_best_result([dead, good], show)

        self.assertEqual([item.url for item in ranked], ["http://indexer/good"])
        self.assertEqual(picked.url, "http://indexer/good")
        history.return_value.has_failed.assert_not_called()

    def test_backlog_picks_the_best_of_several_results(self):
        show = MagicMock()
        show.is_anime = False
        show.name = "Show"
        show.quality = common.Quality.HDTV | common.Quality.FULLHDTV
        episode = SimpleNamespace(episode=1, season=1, show=show)
        lower = SimpleNamespace(name="Show.S01E01.720p.HDTV", quality=common.Quality.HDTV, show=show, url="http://indexer/720", episodes=[episode])
        higher = SimpleNamespace(name="Show.S01E01.1080p.HDTV", quality=common.Quality.FULLHDTV, show=show, url="http://indexer/1080", episodes=[episode])
        provider = _provider(search_mode="episode", search_fallback=False)
        provider.find_search_results.return_value = {1: [lower, higher]}

        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch("sickchill.search.search.show_name_helpers.filter_bad_releases", return_value=True),
            patch("sickchill.search.search.show_name_helpers.has_preferred_words", return_value=False),
            patch("sickchill.search.search.settings.USE_FAILED_DOWNLOADS", False),
            patch("sickchill.search.search.settings.RANDOMIZE_PROVIDERS", False),
            patch("sickchill.search.search.History") as history,
        ):
            history.return_value.is_dead_url.return_value = False
            found = search_providers(show, [episode], manual=False)

        self.assertEqual([item.url for item in found], ["http://indexer/1080"])
        self.assertEqual([item.url for item in found[0].alternatives], ["http://indexer/720"])


class EpisodeTextTests(unittest.TestCase):
    def test_episode_zero_is_kept_and_numbers_are_sorted(self):
        cache = TVCache(GenericProvider("EpisodeText"))
        show = SimpleNamespace(indexerid=7)

        zero = SimpleNamespace(season_number=1, episode_numbers=[0], show=show, quality=4, release_group="G", version=1)
        stored, _control = cache.add_cache_entry("Show.S01E00", "http://example/0", 1, 1, 0, parse_result=zero)
        self.assertEqual(stored["episodes"], "|0|")

        mixed = SimpleNamespace(season_number=1, episode_numbers=[10, 2, None, 2, 0], show=show, quality=4, release_group="G", version=1)
        stored, _control = cache.add_cache_entry("Show.S01", "http://example/mix", 1, 1, 0, parse_result=mixed)
        self.assertEqual(stored["episodes"], "|0|2|10|")

    def test_season_zero_is_stored_and_a_missing_season_defaults_to_one(self):
        cache = TVCache(GenericProvider("EpisodeText"))
        show = SimpleNamespace(indexerid=7)
        special = SimpleNamespace(season_number=0, episode_numbers=[1], show=show, quality=4, release_group="G", version=1)
        stored, _control = cache.add_cache_entry("Show.S00E01", "http://example/s00", 1, 1, 0, parse_result=special)
        self.assertEqual(stored["season"], 0)
        self.assertEqual(stored["episodes"], "|1|")

        missing = SimpleNamespace(season_number=None, episode_numbers=[1], show=show, quality=4, release_group="G", version=1)
        stored, _control = cache.add_cache_entry("Show.S01E01", "http://example/s01", 1, 1, 0, parse_result=missing)
        self.assertEqual(stored["season"], 1)


class SeasonModeCacheTests(unittest.TestCase):
    def test_season_mode_still_searches_when_every_episode_is_cached(self):
        provider = GenericProvider("CacheSeason")
        provider.cache = MagicMock()
        cache_hit = [MagicMock()]
        provider.search = MagicMock(return_value=[])
        provider.get_season_search_strings = MagicMock(return_value=[{"Season": {"Show S01"}}])

        show = MagicMock()
        show.is_anime = False
        episodes = [_episode(1), _episode(2)]
        provider.cache.find_needed_episodes.return_value = {episode: cache_hit for episode in episodes}

        results = provider.find_search_results(show, episodes, "season")

        provider.search.assert_called()
        self.assertEqual(provider.get_season_search_strings.call_count, 1)
        self.assertEqual(results[1], cache_hit)
        self.assertEqual(results[2], cache_hit)

    def test_episode_mode_still_searches_when_cache_covers_all(self):
        provider = GenericProvider("CacheEpisode")
        provider.cache = MagicMock()
        cache_hit = [MagicMock()]
        provider.search = MagicMock(return_value=[])
        provider.get_episode_search_strings = MagicMock(return_value=[{"Episode": {"Show S01E01"}}])

        show = MagicMock()
        show.is_anime = False
        episode = _episode(1)
        provider.cache.find_needed_episodes.return_value = {episode: cache_hit}
        results = provider.find_search_results(show, [episode], "episode")

        provider.search.assert_called()
        provider.get_episode_search_strings.assert_called()
        self.assertEqual(results[1], cache_hit)

    def test_episode_mode_omits_quality_tokens_for_manual(self):
        provider = GenericProvider("QualityEpisode")
        provider.cache = MagicMock()
        provider.cache.find_needed_episodes.return_value = {}
        provider.search = MagicMock(return_value=[])

        def fake_episode_strings(_episode, add_string=""):
            label = "Show S01E01"
            if add_string:
                label = f"{label} {add_string}"
            return [{"Episode": {label}}]

        provider.get_episode_search_strings = MagicMock(side_effect=fake_episode_strings)

        show = MagicMock()
        show.is_anime = False
        show.quality = common.Quality.FULLHDWEBDL
        provider.find_search_results(show, [_episode(1)], "episode", manual_search=True)

        self.assertEqual(provider.get_episode_search_strings.call_args.kwargs.get("add_string", ""), "")
        searched = provider.search.call_args[0][0]
        self.assertEqual(searched["Episode"], {"Show S01E01"})

    def test_episode_mode_omits_quality_tokens_for_backlog(self):
        provider = GenericProvider("QualityEpisodeBacklog")
        provider.cache = MagicMock()
        provider.cache.find_needed_episodes.return_value = {}
        provider.search = MagicMock(return_value=[])

        def fake_episode_strings(_episode, add_string=""):
            label = "Show S01E01"
            if add_string:
                label = f"{label} {add_string}"
            return [{"Episode": {label}}]

        provider.get_episode_search_strings = MagicMock(side_effect=fake_episode_strings)

        show = MagicMock()
        show.is_anime = False
        show.quality = common.Quality.FULLHDTV | common.Quality.FULLHDWEBDL | common.Quality.FULLHDBLURAY
        provider.find_search_results(show, [_episode(1)], "episode")

        self.assertEqual(provider.get_episode_search_strings.call_args.kwargs.get("add_string", ""), "")
        searched = provider.search.call_args[0][0]
        self.assertEqual(searched["Episode"], {"Show S01E01"})

    def test_season_mode_omits_quality_tokens_for_manual(self):
        provider = GenericProvider("QualitySeason")
        provider.cache = MagicMock()
        provider.cache.find_needed_episodes.return_value = {}
        provider.search = MagicMock(return_value=[])
        provider.get_season_search_strings = MagicMock(return_value=[{"Season": {"Show S01"}}])

        show = MagicMock()
        show.is_anime = False
        show.quality = common.Quality.HDTV | common.Quality.FULLHDWEBDL
        provider.find_search_results(show, [_episode(1), _episode(2)], "season", manual_search=True)

        searched = provider.search.call_args[0][0]
        self.assertEqual(searched["Season"], {"Show S01"})

    def test_season_mode_omits_quality_tokens_for_backlog(self):
        provider = GenericProvider("QualitySeasonBacklog")
        provider.cache = MagicMock()
        provider.cache.find_needed_episodes.return_value = {}
        provider.search = MagicMock(return_value=[])
        provider.get_season_search_strings = MagicMock(return_value=[{"Season": {"Show S01"}}])

        show = MagicMock()
        show.is_anime = False
        show.quality = common.Quality.FULLHDTV | common.Quality.FULLHDWEBDL | common.Quality.FULLHDBLURAY
        provider.find_search_results(show, [_episode(1), _episode(2)], "season")

        searched = provider.search.call_args[0][0]
        self.assertEqual(searched["Season"], {"Show S01"})


class ManualBacklogLiveSearchTests(unittest.TestCase):
    def test_manual_skips_rss_cache_update(self):
        provider = _provider(search_mode="episode")
        provider.find_search_results.return_value = {}
        with patch("sickchill.providers.sorted_provider_list", return_value=[provider]):
            search_providers(_show(), [_episode(1)], manual=True)
        provider.cache.update_cache.assert_not_called()

    def test_backlog_still_updates_rss_cache(self):
        provider = _provider(search_mode="episode")
        provider.find_search_results.return_value = {}
        with patch("sickchill.providers.sorted_provider_list", return_value=[provider]):
            search_providers(_show(), [_episode(1)], manual=False)
        provider.cache.update_cache.assert_called()


class FinalQualityTests(unittest.TestCase):
    def _result(self, quality, show_quality):
        show = SimpleNamespace(quality=show_quality, is_anime=False)
        episode = SimpleNamespace(show=show)
        return SimpleNamespace(name="Show.S01E01", quality=quality, episodes=[episode])

    def test_allowed_list_stops_at_any_allowed_quality(self):
        allowed = common.Quality.HDTV | common.Quality.FULLHDTV
        self.assertTrue(is_final_result(self._result(common.Quality.HDTV, allowed)))
        self.assertTrue(is_final_result(self._result(common.Quality.FULLHDTV, allowed)))
        self.assertTrue(is_final_result(self._result(common.Quality.HDTV, common.Quality.HDTV)))
        self.assertFalse(is_final_result(self._result(common.Quality.SDTV, allowed)))

    def test_any_preferred_quality_ends_the_search(self):
        quality = common.Quality.combineQualities([common.Quality.HDTV], [common.Quality.FULLHDTV, common.Quality.FULLHDBLURAY])
        self.assertFalse(is_final_result(self._result(common.Quality.HDTV, quality)))
        self.assertTrue(is_final_result(self._result(common.Quality.FULLHDTV, quality)))
        self.assertTrue(is_final_result(self._result(common.Quality.FULLHDBLURAY, quality)))


class CandidateMergeTests(unittest.TestCase):
    def test_lower_quality_urls_from_the_other_provider_are_kept(self):
        hd = SimpleNamespace(quality=common.Quality.FULLHDTV, url="http://a/1080", name="a")
        sd = SimpleNamespace(quality=common.Quality.HDTV, url="http://b/720", name="b")
        duplicate = SimpleNamespace(quality=common.Quality.HDTV, url="http://a/1080", name="dup")

        self.assertEqual([item.url for item in _merge_ranked_candidates([hd], [sd])], ["http://a/1080", "http://b/720"])
        self.assertEqual([item.url for item in _merge_ranked_candidates([sd], [hd])], ["http://a/1080", "http://b/720"])
        self.assertEqual([item.url for item in _merge_ranked_candidates([hd], [duplicate])], ["http://a/1080"])


class SearchProviderCoverageTests(unittest.TestCase):
    def _pick(self, results, _show):
        items = results if isinstance(results, list) else [results]
        return items[0] if items else None

    class _Result(object):
        def __init__(self, name, quality, episodes, show, url):
            self.name = name
            self.quality = quality
            self.episodes = episodes
            self.show = show
            self.url = url

    def test_better_single_keeps_the_rest_of_a_multi_result(self):
        show = _show()
        # 720p is Allowed and 1080p is Preferred, so the first provider is not final and the second is still searched.
        show.quality = common.Quality.combineQualities([common.Quality.HDTV], [common.Quality.FULLHDTV])

        class Episode(object):
            def __init__(self, number):
                self.episode = number
                self.season = 1
                self.show = show

        episodes = [Episode(1), Episode(2)]
        multi = self._Result("Show.S01E01E02", common.Quality.HDTV, list(episodes), show, "http://multi")
        single = self._Result("Show.S01E01", common.Quality.FULLHDTV, [episodes[0]], show, "http://single")
        first = _provider(search_mode="episode", search_fallback=False)
        second = _provider(search_mode="episode", search_fallback=False)
        first.name = "First"
        second.name = "Second"
        first.find_search_results.return_value = {common.MULTI_EP_RESULT: [multi]}
        second.find_search_results.return_value = {1: [single]}

        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[first, second]),
            patch("sickchill.search.search.pick_best_result", side_effect=self._pick),
            patch("sickchill.search.search._ranked_results", side_effect=lambda results, _show: list(results)),
        ):
            found = search_providers(show, episodes, manual=True)

        self.assertCountEqual([item.url for item in found], ["http://multi", "http://single"])
        self.assertCountEqual(next(item.episodes for item in found if item.url == "http://multi"), episodes)

    def test_overlapping_multis_count_each_episode_once(self):
        show = _show()
        show.quality = common.Quality.HDTV

        class Episode(object):
            def __init__(self, number):
                self.episode = number
                self.season = 1
                self.show = show

        episodes = [Episode(number) for number in (1, 2, 3, 4)]
        first_pack = self._Result("Show.S01E01E02", common.Quality.HDTV, [episodes[0], episodes[1]], show, "http://e12")
        second_pack = self._Result("Show.S01E02E03", common.Quality.HDTV, [episodes[1], episodes[2]], show, "http://e23")
        first = _provider(search_mode="episode", search_fallback=False)
        second = _provider(search_mode="episode", search_fallback=False)
        first.name = "First"
        second.name = "Second"
        first.find_search_results.return_value = {common.MULTI_EP_RESULT: [first_pack, second_pack]}
        second.find_search_results.return_value = {}

        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[first, second]),
            patch("sickchill.search.search.pick_best_result", side_effect=self._pick),
            patch("sickchill.search.search._ranked_results", side_effect=lambda results, _show: list(results)),
            patch("sickchill.search.search.is_final_result", return_value=True),
        ):
            search_providers(show, episodes, manual=True)

        second.find_search_results.assert_called()


class CacheTimestampTests(unittest.TestCase):
    def test_aware_datetime_uses_the_utc_instant(self):
        aware = datetime.datetime(2024, 1, 1, 10, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=-5)))
        wall_as_utc = int(aware.replace(tzinfo=datetime.timezone.utc).timestamp())

        self.assertEqual(TVCache._epoch_seconds(aware), int(aware.timestamp()))
        self.assertNotEqual(TVCache._epoch_seconds(aware), wall_as_utc)

    def test_naive_datetime_uses_mktime(self):
        naive = datetime.datetime(2024, 6, 1, 12, 0)
        self.assertEqual(TVCache._epoch_seconds(naive), int(time.mktime(naive.timetuple())))


class CacheRefreshMarkerTests(unittest.TestCase):
    def _cache(self):
        cache = TVCache(GenericProvider("Marker"))
        cache.search_params = {"RSS": [""]}
        return cache

    def test_failed_upsert_does_not_advance_the_marker(self):
        cache = self._cache()
        with (
            patch.object(cache, "should_update", return_value=True),
            patch.object(cache, "_get_rss_data", return_value={"entries": ["item"]}),
            patch.object(cache, "_check_auth", return_value=True),
            patch.object(cache, "_clear_cache"),
            patch.object(cache, "_parse_item", return_value=({"name": "n"}, {"url": "u"})),
            patch.object(cache, "get_db") as get_db,
            patch.object(cache, "set_last_update") as mark,
        ):
            get_db.return_value.mass_upsert.return_value = False
            cache.update_cache()
        mark.assert_not_called()

    def test_upsert_error_does_not_advance_the_marker(self):
        cache = self._cache()
        with (
            patch.object(cache, "should_update", return_value=True),
            patch.object(cache, "_get_rss_data", return_value={"entries": ["item"]}),
            patch.object(cache, "_check_auth", return_value=True),
            patch.object(cache, "_clear_cache"),
            patch.object(cache, "_parse_item", return_value=({"name": "n"}, {"url": "u"})),
            patch.object(cache, "get_db") as get_db,
            patch.object(cache, "set_last_update") as mark,
        ):
            get_db.return_value.mass_upsert.side_effect = RuntimeError("disk")
            cache.update_cache()
        mark.assert_not_called()

    def test_empty_feed_still_advances_the_marker(self):
        cache = self._cache()
        with (
            patch.object(cache, "should_update", return_value=True),
            patch.object(cache, "_get_rss_data", return_value={"entries": []}),
            patch.object(cache, "_check_auth", return_value=True),
            patch.object(cache, "_clear_cache"),
            patch.object(cache, "get_db") as get_db,
            patch.object(cache, "set_last_update") as mark,
        ):
            cache.update_cache()
        mark.assert_called_once()
        get_db.return_value.mass_upsert.assert_not_called()


class DailyPrepareTests(unittest.TestCase):
    def test_prepare_failure_clears_am_active(self):
        searcher = DailySearcher()
        database = MagicMock()
        database.select.side_effect = RuntimeError("db")
        with (
            patch("sickchill.search.dailysearcher.network_timezones.network_dict", {"n": 1}),
            patch("sickchill.search.dailysearcher.sc_today", return_value=datetime.date(2026, 1, 1)),
            patch("sickchill.search.dailysearcher.db.DBConnection", return_value=database),
        ):
            with self.assertRaises(RuntimeError):
                searcher.run()
            self.assertFalse(searcher.amActive)
            with self.assertRaises(RuntimeError):
                searcher.run()
        self.assertEqual(database.select.call_count, 2)
        self.assertFalse(searcher.amActive)

    def _prepare(self, status, season):
        episode = MagicMock()
        episode.season = season
        episode.status = status
        episode.lock = MagicMock()
        episode.pretty_name = "Show S00E01"
        episode.get_sql.return_value = ["SQL"]
        show = MagicMock()
        show.paused = False
        show.airs = ""
        show.indexerid = 1
        show.default_ep_status = common.WANTED
        show.get_episode.return_value = episode
        database = MagicMock()
        database.select.return_value = [{"showid": 1, "airdate": 2, "season": season, "episode": 1}]
        with (
            patch("sickchill.search.dailysearcher.network_timezones.network_dict", {"n": 1}),
            patch("sickchill.search.dailysearcher.sc_today", return_value=datetime.date(2026, 1, 1)),
            patch("sickchill.search.dailysearcher.db.DBConnection", return_value=database),
            patch("sickchill.search.dailysearcher.Show.find", return_value=show),
            patch("sickchill.search.dailysearcher.settings.searchQueueScheduler"),
        ):
            DailySearcher()._prepare()
        return episode, database

    def test_snatched_season_zero_is_not_marked_skipped(self):
        episode, database = self._prepare(common.SNATCHED, 0)
        self.assertEqual(episode.status, common.SNATCHED)
        database.mass_action.assert_called_once_with([["SQL"]])

    def test_unaired_season_zero_is_skipped(self):
        episode, database = self._prepare(common.UNAIRED, 0)
        self.assertEqual(episode.status, common.SKIPPED)
        database.mass_action.assert_called_once_with([["SQL"]])


class PreferredProperStatusTests(unittest.TestCase):
    def _snatch(self, name):
        show = SimpleNamespace(
            quality=common.Quality.combineQualities([common.Quality.HDTV], [common.Quality.HDTV]),
            is_anime=False,
            indexerid=1,
            name="Show",
        )
        episode = MagicMock()
        episode.show = show
        episode.airdate = datetime.date(2000, 1, 1)
        episode.season = 1
        episode.episode = 1
        result = SimpleNamespace(
            name=name,
            url="http://example/file.nzb",
            episodes=[episode],
            quality=common.Quality.HDTV,
            is_torrent=False,
            is_nzb=True,
            is_nzbdata=False,
            provider=SimpleNamespace(name="NZB"),
            show=show,
            result_type="nzb",
        )
        plugin = MagicMock()
        plugin.send.return_value = True
        with (
            patch("sickchill.search.search.settings.ALLOW_HIGH_PRIORITY", False),
            patch("sickchill.search.search.settings.NZB_METHOD", "nzbget"),
            patch("sickchill.search.search.settings.USE_TRAKT", False),
            patch("sickchill.plugins.manager.plugin_manager.get", return_value=plugin),
            patch("sickchill.search.search.History") as history,
            patch("sickchill.search.search.ui.notifications.message"),
            patch("sickchill.search.search.notifiers.notify_snatch"),
            patch("sickchill.search.search.notifiers.trakt_notifier.trakt_episode_data_generate", return_value=None),
            patch("sickchill.search.search.db.DBConnection"),
        ):
            history.return_value.is_dead_url.return_value = False
            self.assertTrue(snatch_episode(result))
        return episode, plugin

    def test_preferred_proper_stays_snatched_proper(self):
        episode, plugin = self._snatch("Show.S01E01.PROPER.720p.HDTV-GRP")
        status, _quality = common.Quality.splitCompositeStatus(episode.status)
        self.assertEqual(status, common.SNATCHED_PROPER)
        self.assertTrue(plugin.send.call_args.kwargs["proper"])

    def test_ordinary_preferred_snatch_is_snatched_best(self):
        episode, plugin = self._snatch("Show.S01E01.720p.HDTV-GRP")
        status, _quality = common.Quality.splitCompositeStatus(episode.status)
        self.assertEqual(status, common.SNATCHED_BEST)
        self.assertFalse(plugin.send.call_args.kwargs["proper"])


def _save_show(indexer_id, name):
    show = TVShow(1, indexer_id, "en")
    show.name = name
    show.quality = common.HD1080p
    show.save_to_db()
    return show


def _save_episode(show, season, episode, status, airdate):
    episode_object = show.get_episode(season, episode)
    episode_object.name = f"S{season:02}E{episode:02}"
    episode_object.status = status
    episode_object.airdate = airdate
    episode_object.save_to_db()
    return episode_object


def _hydrate_episode_from_db_row(episode, season, episode_number, allow_indexer=True, db_row=None):
    _ = allow_indexer
    episode.load_from_db(season, episode_number, row=db_row)


class SeasonPackEmptyEpisodeTests(conftest.SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        self.require_words = settings.REQUIRE_WORDS
        settings.REQUIRE_WORDS = ""

    def tearDown(self):
        settings.REQUIRE_WORDS = self.require_words
        super().tearDown()

    def test_season_pack_with_no_episodes_is_returned_when_every_episode_is_wanted(self):
        today = sc_today()
        show = _save_show(9701, "Season Pack Empty")
        show.quality = common.Quality.HDTV
        show.save_to_db()
        first = _save_episode(show, 1, 1, common.WANTED, today)
        second = _save_episode(show, 1, 2, common.WANTED, today)
        settings.show_list = [show]
        show.flush_episodes()

        pack = SimpleNamespace(
            name="Season.Pack.Empty.S01.720p.HDTV.x264-GROUP",
            quality=common.Quality.HDTV,
            episodes=[],
            show=show,
            url="http://pack",
            provider=SimpleNamespace(name="FakeProvider", provider_type="nzb"),
        )
        provider = _provider(search_mode="season", search_fallback=False)
        provider.find_search_results.return_value = {common.SEASON_RESULT: [pack]}

        with (
            patch("sickchill.providers.sorted_provider_list", return_value=[provider]),
            patch.object(TVEpisode, "specify_episode", _hydrate_episode_from_db_row),
        ):
            found = search_providers(show, [first, second], manual=False)

        self.assertEqual([item.url for item in found], ["http://pack"])
        self.assertEqual(sorted(episode.episode for episode in found[0].episodes), [1, 2])


class SearchHydrationTests(conftest.SickChillTestDBCase):
    def test_wanted_episodes_hydrates_from_preloaded_rows(self):
        today = sc_today()
        show = _save_show(9601, "Daily Hydration")
        _save_episode(show, 1, 1, common.WANTED, today)
        _save_episode(show, 0, 1, common.WANTED, today)
        settings.show_list = [show]
        show.flush_episodes()

        seen_rows = []
        original = show.get_episode

        def tracking_get_episode(*args, **kwargs):
            seen_rows.append(kwargs.get("db_row"))
            return original(*args, **kwargs)

        show.get_episode = tracking_get_episode
        traced = []
        original_select = db.DBConnection.select

        def counting_select(self, query, args=None):
            traced.append(query)
            return original_select(self, query, args)

        db.DBConnection.select = counting_select
        try:
            with patch.object(TVEpisode, "specify_episode", _hydrate_episode_from_db_row):
                wanted = wanted_episodes(show, today - datetime.timedelta(days=1))
        finally:
            db.DBConnection.select = original_select

        self.assertEqual([(episode.season, episode.episode) for episode in wanted], [(1, 1)])
        self.assertEqual(wanted[0].name, "S01E01")
        self.assertEqual(wanted[0].status, common.WANTED)
        self.assertEqual(wanted[0].airdate, today)
        self.assertTrue(seen_rows)
        self.assertIsNotNone(seen_rows[0])
        join_queries = [query for query in traced if "FROM tv_episodes JOIN tv_shows" in query]
        self.assertEqual(len(join_queries), 1)

    def test_backlog_segments_hydrate_from_preloaded_rows(self):
        today = sc_today()
        show = _save_show(9602, "Backlog Hydration")
        _save_episode(show, 1, 1, common.WANTED, today)
        _save_episode(show, 1, 2, common.WANTED, today)
        settings.show_list = [show]
        show.flush_episodes()

        seen_rows = []
        original = show.get_episode

        def tracking_get_episode(*args, **kwargs):
            seen_rows.append(kwargs.get("db_row"))
            return original(*args, **kwargs)

        show.get_episode = tracking_get_episode
        with patch.object(TVEpisode, "specify_episode", _hydrate_episode_from_db_row):
            segments = BacklogSearcher._get_segments(show, datetime.date.min)
        hydrated = sorted(
            ((episode.season, episode.episode, episode.name, episode.status, episode.airdate) for season in segments.values() for episode in season)
        )

        self.assertEqual(
            hydrated,
            [(1, 1, "S01E01", common.WANTED, today), (1, 2, "S01E02", common.WANTED, today)],
        )
        self.assertEqual(len(seen_rows), 2)
        self.assertTrue(all(row is not None for row in seen_rows))


if __name__ == "__main__":
    unittest.main(verbosity=2)
