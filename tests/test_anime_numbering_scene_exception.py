"""Anime numbering mode gates absolute conversion; scene-exception seasons override SxxExx."""

from __future__ import annotations

import logging
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from sickchill.common import ANIME_ABSOLUTE, ANIME_NONE, ANIME_SEASON_EPISODE
from sickchill.process.name_parser.parser import NameParser, name_parser_cache
from sickchill.show import scene_exceptions

TYBW_NAME = "Bleach - Thousand Year Blood War - S01E41 - GOD OF THUNDER.mkv"
ABSOLUTE_NAME = "Show Name - 265.mkv"


def _show(anime_mode: int, *, scene: bool = False, name: str = "Bleach"):
    return SimpleNamespace(
        anime=anime_mode,
        is_anime=anime_mode > 0,
        is_scene=scene,
        indexerid=74796,
        indexer=1,
        name=name,
        show_name=name,
        custom_name="",
    )


class ExceptionSeasonTests(unittest.TestCase):
    def test_specific_season_wins_over_generic_row(self):
        rows = [(74796, -1), (74796, 17)]
        with patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=rows):
            self.assertEqual(scene_exceptions.get_exception_season("Bleach - Thousand Year Blood War"), 17)
            self.assertEqual(scene_exceptions.get_exception_season("Bleach - Thousand Year Blood War", 74796), 17)

    def test_generic_season_is_ignored(self):
        with patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=[(74796, -1)]):
            self.assertIsNone(scene_exceptions.get_exception_season("Bleach"))
            self.assertIsNone(scene_exceptions.get_exception_season("Bleach", 74796))

    def test_missing_name_is_ignored(self):
        with patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=[(None, None)]):
            self.assertIsNone(scene_exceptions.get_exception_season("nothing useful"))

    def test_specials_season_is_kept(self):
        rows = [(74796, -1), (74796, 0)]
        with patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=rows):
            self.assertEqual(scene_exceptions.get_exception_season("Bleach Specials"), 0)
            self.assertEqual(scene_exceptions.get_exception_season("Bleach Specials", 74796), 0)

    def test_other_show_season_is_ignored(self):
        rows = [(99999, 17), (74796, -1)]
        with patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=rows):
            self.assertIsNone(scene_exceptions.get_exception_season("Bleach - Thousand Year Blood War", 74796))
            self.assertEqual(scene_exceptions.get_exception_season("Bleach - Thousand Year Blood War"), 17)


class AnimeNumberingSceneExceptionTests(unittest.TestCase):
    def _parse(self, show, name, exception):
        with (
            patch("sickchill.show.scene_exceptions.get_scene_exception_by_name", return_value=exception) as exception_by_name,
            patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=[exception]) as exception_rows,
            patch("sickchill.helper.helpers.get_show", return_value=None),
            patch("sickchill.helper.helpers.get_all_episodes_from_absolute_number", return_value=(2, [21])) as absolute_map,
            patch("sickchill.helper.helpers.get_absolute_number_from_season_and_episode", return_value=400) as season_absolute,
            patch("sickchill.show.scene_numbering.get_indexer_numbering", side_effect=lambda *args, **kwargs: (args[2], args[3])) as scene_map,
            patch("sickchill.show.scene_numbering.get_indexer_absolute_numbering", side_effect=lambda *args, **kwargs: args[2]) as scene_absolute,
            self.assertLogs("sickchill", level=logging.DEBUG) as logs,
        ):
            result = NameParser(show_object=show, parse_method="anime" if show.is_anime else "normal").parse(name, cache_result=False)
        return (
            result,
            logs.output,
            {
                "exception_by_name": exception_by_name,
                "exception_rows": exception_rows,
                "absolute_map": absolute_map,
                "season_absolute": season_absolute,
                "scene_map": scene_map,
                "scene_absolute": scene_absolute,
            },
        )

    def test_season_episode_mode_applies_tybw_exception(self):
        show = _show(ANIME_SEASON_EPISODE)
        result, logs, mocks = self._parse(show, TYBW_NAME, (74796, 17))

        self.assertEqual(result.season_number, 17)
        self.assertEqual(result.episode_numbers, [41])
        mocks["absolute_map"].assert_not_called()
        mocks["exception_rows"].assert_called_with("Bleach - Thousand Year Blood War")
        self.assertTrue(any("Applying scene exception season 17" in line for line in logs))
        self.assertTrue(any("S17E41" in line for line in logs))
        self.assertTrue(any("numbering mode season/episode" in line for line in logs))

    def test_absolute_mode_keeps_absolute_conversion(self):
        show = _show(ANIME_ABSOLUTE, name="Show Name")
        result, logs, mocks = self._parse(show, ABSOLUTE_NAME, (1, -1))

        mocks["absolute_map"].assert_called_once()
        self.assertEqual(mocks["absolute_map"].call_args.args[1], [265])
        self.assertEqual(result.season_number, 2)
        self.assertEqual(result.episode_numbers, [21])
        self.assertEqual(result.ab_episode_numbers, [265])
        self.assertTrue(any("numbering mode absolute" in line for line in logs))
        self.assertFalse(any("Applying scene exception season" in line for line in logs))

    def test_absolute_mode_without_absolute_numbers_still_honours_exception(self):
        show = _show(ANIME_ABSOLUTE)
        result, _logs, mocks = self._parse(show, TYBW_NAME, (74796, 17))

        mocks["absolute_map"].assert_not_called()
        self.assertEqual(result.season_number, 17)
        self.assertEqual(result.episode_numbers, [41])

    def test_season_episode_mode_without_exception_keeps_filename(self):
        show = _show(ANIME_SEASON_EPISODE)
        result, logs, mocks = self._parse(show, TYBW_NAME, (None, None))

        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [41])
        mocks["absolute_map"].assert_not_called()
        self.assertFalse(any("Applying scene exception season" in line for line in logs))

    def test_generic_exception_does_not_override_season(self):
        show = _show(ANIME_SEASON_EPISODE)
        result, logs, _mocks = self._parse(show, TYBW_NAME, (74796, -1))

        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [41])
        self.assertFalse(any("Applying scene exception season" in line for line in logs))

    def test_non_anime_show_is_unchanged(self):
        show = _show(ANIME_NONE, name="Show Name")
        result, _logs, mocks = self._parse(show, "Show Name - S01E02 - Ep Name.mkv", (74796, 17))

        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [2])
        mocks["exception_by_name"].assert_not_called()
        mocks["absolute_map"].assert_not_called()
        mocks["season_absolute"].assert_not_called()

    def test_scene_numbering_runs_after_exception_season(self):
        show = _show(ANIME_SEASON_EPISODE, scene=True)

        def scene_to_indexer(_indexer_id, _indexer, season, episode, fallback_to_xem=True):
            self.assertEqual(season, 17)
            return 17, episode + 1

        with (
            patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=[(74796, 17)]),
            patch("sickchill.helper.helpers.get_show", return_value=None),
            patch("sickchill.helper.helpers.get_all_episodes_from_absolute_number") as absolute_map,
            patch("sickchill.helper.helpers.get_absolute_number_from_season_and_episode", return_value=400) as season_absolute,
            patch("sickchill.show.scene_numbering.get_indexer_numbering", side_effect=scene_to_indexer),
        ):
            result = NameParser(show_object=show, parse_method="anime").parse(TYBW_NAME, cache_result=False)

        absolute_map.assert_not_called()
        season_absolute.assert_called_once()
        self.assertEqual(season_absolute.call_args.args[1:], (17, 42))
        self.assertEqual(result.season_number, 17)
        self.assertEqual(result.episode_numbers, [42])
        self.assertEqual(result.ab_episode_numbers, [400])

    def test_exception_season_zero_overrides_specials(self):
        show = _show(ANIME_SEASON_EPISODE)
        result, logs, mocks = self._parse(show, "Show Name - S01E05 - Title.mkv", (74796, 0))

        mocks["absolute_map"].assert_not_called()
        # get_absolute_number_from_season_and_episode ignores season 0; the override still lands.
        self.assertEqual(result.season_number, 0)
        self.assertEqual(result.episode_numbers, [5])
        self.assertTrue(any("Applying scene exception season 0" in line for line in logs))
        self.assertTrue(any("S00E05" in line for line in logs))

    def test_other_show_exception_does_not_override(self):
        show = _show(ANIME_SEASON_EPISODE)
        result, logs, mocks = self._parse(show, TYBW_NAME, (99999, 17))

        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [41])
        mocks["absolute_map"].assert_not_called()
        self.assertFalse(any("Applying scene exception season" in line for line in logs))

    def test_skip_scene_detection_keeps_filename_season(self):
        show = _show(ANIME_SEASON_EPISODE)
        with (
            patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=[(74796, 17)]) as exception_rows,
            patch("sickchill.helper.helpers.get_show", return_value=None),
            patch("sickchill.helper.helpers.get_absolute_number_from_season_and_episode", return_value=None),
        ):
            result = NameParser(show_object=show, parse_method="anime").parse(TYBW_NAME, cache_result=False, skip_scene_detection=True)

        exception_rows.assert_not_called()
        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [41])

    def test_season_episode_mode_converts_absolute_when_no_season(self):
        show = _show(ANIME_SEASON_EPISODE, name="Show Name")
        result, _logs, mocks = self._parse(show, ABSOLUTE_NAME, (74796, 17))

        mocks["absolute_map"].assert_called_once()
        self.assertEqual(mocks["absolute_map"].call_args.args[1], [265])
        self.assertEqual(result.season_number, 2)
        self.assertEqual(result.episode_numbers, [21])
        mocks["exception_rows"].assert_not_called()


class ParserCacheIdentityTests(unittest.TestCase):
    def setUp(self):
        name_parser_cache.data.clear()

    def tearDown(self):
        name_parser_cache.data.clear()

    @contextmanager
    def _patches(self, show, rows):
        with (
            patch("sickchill.show.scene_exceptions.get_scene_exception_by_name", return_value=rows[0]),
            patch("sickchill.show.scene_exceptions.get_scene_exception_by_name_multiple", return_value=rows),
            patch("sickchill.helper.helpers.get_show", return_value=show),
            patch("sickchill.helper.helpers.get_all_episodes_from_absolute_number", return_value=(2, [21])),
            patch("sickchill.helper.helpers.get_absolute_number_from_season_and_episode", return_value=400),
            patch("sickchill.show.scene_numbering.get_indexer_numbering", side_effect=lambda *args, **kwargs: (args[2], args[3])),
            patch("sickchill.show.scene_numbering.get_indexer_absolute_numbering", side_effect=lambda *args, **kwargs: args[2]),
        ):
            yield

    def test_cache_key_includes_skip_and_anime_mode(self):
        show = _show(ANIME_SEASON_EPISODE)
        parser = NameParser(show_object=show, parse_method="anime")
        season_key = parser._cache_key(TYBW_NAME, skip_scene_detection=False)
        self.assertEqual(season_key, (TYBW_NAME, (1, 74796), "anime", False, ANIME_SEASON_EPISODE))

        show.anime = ANIME_ABSOLUTE
        absolute_key = parser._cache_key(TYBW_NAME, skip_scene_detection=False)
        self.assertEqual(absolute_key, (TYBW_NAME, (1, 74796), "anime", False, ANIME_ABSOLUTE))
        self.assertNotEqual(absolute_key, season_key)

        skip_key = parser._cache_key(TYBW_NAME, skip_scene_detection=True)
        self.assertEqual(skip_key, (TYBW_NAME, (1, 74796), "anime", True, ANIME_ABSOLUTE))
        self.assertEqual(parser._cache_key(TYBW_NAME, skip_scene_detection=True), skip_key)

        show.is_scene = True
        self.assertEqual(parser._cache_key(TYBW_NAME, skip_scene_detection=True), skip_key)

        bare = NameParser(parse_method="anime")
        self.assertEqual(bare._cache_key("x"), ("x", None, "anime", False, None))
        self.assertNotEqual(bare._cache_key("x", True), bare._cache_key("x", False))

    def test_skip_scene_detection_does_not_reuse_exception_season(self):
        show = _show(ANIME_SEASON_EPISODE)
        parser = NameParser(show_object=show, parse_method="anime")
        with self._patches(show, [(74796, 17)]):
            detected = parser.parse(TYBW_NAME, cache_result=True, skip_scene_detection=False)
            detected_again = parser.parse(TYBW_NAME, cache_result=True, skip_scene_detection=False)
            skipped = parser.parse(TYBW_NAME, cache_result=True, skip_scene_detection=True)
            skipped_again = parser.parse(TYBW_NAME, cache_result=True, skip_scene_detection=True)
            detected_still = parser.parse(TYBW_NAME, cache_result=True, skip_scene_detection=False)

        self.assertEqual(detected.season_number, 17)
        self.assertEqual(detected.episode_numbers, [41])
        self.assertIs(detected_again, detected)
        self.assertEqual(skipped.season_number, 1)
        self.assertEqual(skipped.episode_numbers, [41])
        self.assertIsNot(skipped, detected)
        self.assertIs(skipped_again, skipped)
        self.assertIs(detected_still, detected)
        self.assertEqual(detected_still.season_number, 17)

    def test_show_object_mode_change_reparses(self):
        show = _show(ANIME_SEASON_EPISODE)
        parser = NameParser(show_object=show, parse_method="anime")
        with self._patches(show, [(74796, 17)]):
            first = parser.parse(TYBW_NAME, cache_result=True)
            show.anime = ANIME_ABSOLUTE
            second = parser.parse(TYBW_NAME, cache_result=True)

        self.assertEqual(first.season_number, 17)
        self.assertIsNot(second, first)
        self.assertEqual(second.season_number, 17)
        self.assertEqual(second.episode_numbers, [41])

    def test_enabled_scene_numbering_returns_converted_episode(self):
        show = _show(ANIME_SEASON_EPISODE, scene=True)
        parser = NameParser(show_object=show, parse_method="anime")

        def scene_to_indexer(_indexer_id, _indexer, season, episode, fallback_to_xem=True):
            return season, episode + 1

        with (
            self._patches(show, [(74796, 17)]),
            patch("sickchill.show.scene_numbering.get_indexer_numbering", side_effect=scene_to_indexer),
        ):
            result = parser.parse(TYBW_NAME, cache_result=True)

        self.assertEqual(result.season_number, 17)
        self.assertEqual(result.episode_numbers, [42])

    def test_drop_show_removes_only_that_show(self):
        bleach = SimpleNamespace(show=SimpleNamespace(indexer=1, indexerid=74796))
        other = SimpleNamespace(show=SimpleNamespace(indexer=1, indexerid=1))
        same_id_other_indexer = SimpleNamespace(show=SimpleNamespace(indexer=2, indexerid=74796))
        name_parser_cache[("a", None, "anime", False, None)] = bleach
        name_parser_cache[("b", (1, 74796), "anime", True, ANIME_SEASON_EPISODE)] = bleach
        name_parser_cache[("c", None, "normal", False, None)] = other
        name_parser_cache[("d", (2, 74796), "anime", False, ANIME_ABSOLUTE)] = same_id_other_indexer

        name_parser_cache.drop_show(1, 74796)

        self.assertEqual(list(name_parser_cache.data), [("c", None, "normal", False, None), ("d", (2, 74796), "anime", False, ANIME_ABSOLUTE)])

    def test_no_show_object_cache_follows_drop_show(self):
        show = _show(ANIME_SEASON_EPISODE)
        parser = NameParser(parse_method="anime")
        with self._patches(show, [(74796, 17)]):
            first = parser.parse(TYBW_NAME, cache_result=True)
            show.anime = ANIME_ABSOLUTE
            stale = parser.parse(TYBW_NAME, cache_result=True)
            name_parser_cache.drop_show(show.indexer, show.indexerid)
            second = parser.parse(TYBW_NAME, cache_result=True)

        self.assertEqual(first.season_number, 17)
        self.assertIs(stale, first)
        self.assertIsNot(second, first)
        self.assertEqual(second.season_number, 17)

    def test_anime_setter_drops_cache_only_when_mode_changes(self):
        from sickchill.tv import TVShow

        show = TVShow.__new__(TVShow)
        show._anime = ANIME_SEASON_EPISODE
        show._scene = 0
        show.indexer = 1
        show.indexerid = 74796
        show.dirty = False

        with patch("sickchill.tv.name_parser_cache") as cache:
            show.anime = ANIME_ABSOLUTE
        cache.drop_show.assert_called_once_with(1, 74796)
        self.assertEqual(show.anime, ANIME_ABSOLUTE)

        with patch("sickchill.tv.name_parser_cache") as cache:
            show.anime = ANIME_ABSOLUTE
        cache.drop_show.assert_not_called()

        with patch("sickchill.tv.name_parser_cache") as cache:
            show.scene = 1
        cache.drop_show.assert_not_called()
