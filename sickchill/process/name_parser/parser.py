import os
import os.path
import re
from collections import OrderedDict
from datetime import date
from operator import attrgetter
from threading import Lock
from typing import TYPE_CHECKING, Any

from dateutil.parser import parse

import sickchill
from sickchill import common, db, logger
from sickchill.common import uses_absolute_numbering
from sickchill.helper import helpers
from sickchill.helper.common import remove_extension
from sickchill.process.name_parser import regexes
from sickchill.show import scene_exceptions, scene_numbering

if TYPE_CHECKING:
    from sickchill.tv import TVShow

# One substitution for dots, underscores, a trailing year, a trailing hyphen, and a leading [group].
_SERIES_NAME_CLEAN = re.compile(
    r"(?P<brackets>^\[.*])|(?P<trail>-$)|(?P<underscore>_)"
    r"|(?P<year>(?<=\d)\.(?=\d{4}))|(?P<between>(?<=\D)\.(?!\s)(?=\D))"
    r"|(?P<after_letter>(?<=\D)\.(?!\s))|(?P<before_letter>\.(?!\s)(?=\D))"
)
_GENERIC_SEASON_DIR = re.compile(r"season[ ._-]*\d+", re.IGNORECASE)
_COMPILED_REGEXES = {}


def _compile_regex_mode(regex_lists, label):
    compiled = []
    for regex_list in regex_lists:
        for cur_pattern_num, (cur_pattern_name, cur_pattern) in enumerate(regex_list):
            try:
                cur_regex = re.compile(cur_pattern, re.VERBOSE | re.IGNORECASE)
            except re.error as error_message:
                logger.info(f"WARNING: Invalid episode_pattern using {label} regexes, {error_message}. {cur_pattern}")
            else:
                compiled.append((cur_pattern_num, cur_pattern_name, cur_regex))
    return compiled


def _compiled_regexes(mode):
    compiled = _COMPILED_REGEXES.get(mode)
    if compiled is None:
        if mode == "anime":
            compiled = _compile_regex_mode([regexes.anime_regexes], "ANIME")
        elif mode == "normal":
            compiled = _compile_regex_mode([regexes.normal_regexes], "NORMAL")
        else:
            compiled = _compile_regex_mode([regexes.normal_regexes, regexes.anime_regexes], "ALL")
        _COMPILED_REGEXES[mode] = compiled
    return compiled


def _clean_series_repl(match):
    if match.group("brackets") or match.group("trail"):
        return ""
    return " "


class NameParser(object):
    ALL_REGEX = 0
    NORMAL_REGEX = 1
    ANIME_REGEX = 2

    def __init__(self, filename: bool = True, show_object=None, try_indexers: bool = False, naming_pattern: bool = False, parse_method: str | None = None):
        self.filename: bool = filename
        self.show_object: TVShow = show_object
        self.try_indexers: bool = try_indexers
        self.naming_pattern = naming_pattern

        if (self.show_object and not self.show_object.is_anime) or parse_method == "normal":
            self.parse_method = "normal"
        elif (self.show_object and self.show_object.is_anime) or parse_method == "anime":
            self.parse_method = "anime"
        else:
            self.parse_method = "all"
        self.compiled_regexes = _compiled_regexes(self.parse_method)

    @staticmethod
    def _is_contiguous(episodes):
        """True when episode numbers form an unbroken inclusive range."""
        if not episodes:
            return False
        ordered = sorted(episodes)
        return ordered == list(range(ordered[0], ordered[-1] + 1))

    @staticmethod
    def clean_series_name(series_name):
        """Cleans up series name by removing any . and _
        characters, along with any trailing hyphens.

        Is basically equivalent to replacing all _ and . with a
        space, but handles decimal numbers in string.
        Stolen from dbr's tvnamer
        """

        return _SERIES_NAME_CLEAN.sub(_clean_series_repl, series_name).strip()

    def _parse_string(self, name, skip_scene_detection=False):
        if not name:
            return

        matches = []
        best_result = None

        for cur_regex_num, cur_regex_name, cur_regex in self.compiled_regexes:
            match = cur_regex.match(name)

            if not match:
                continue

            result = ParseResult(name)
            result.which_regex = [cur_regex_name]
            result.score = 0 - cur_regex_num

            named_groups = match.groupdict()

            if "series_name" in named_groups:
                result.series_name = match.group("series_name")
                if result.series_name:
                    result.series_name = self.clean_series_name(result.series_name)
                    result.score += 1

            if "series_num" in named_groups and match.group("series_num"):
                result.score += 1

            if "season_num" in named_groups:
                tmp_season = int(match.group("season_num"))
                if cur_regex_name == "bare" and tmp_season in (19, 20):
                    continue
                if cur_regex_name == "fov" and tmp_season > 500:
                    continue

                result.season_number = tmp_season
                result.score += 1

            if "ep_num" in named_groups:
                ep_num = self._convert_number(match.group("ep_num"))
                if "extra_ep_num" in named_groups and match.group("extra_ep_num"):
                    # The regex keeps the first and last episode. The numbers between them are included.
                    tmp_episodes = list(range(ep_num, self._convert_number(match.group("extra_ep_num")) + 1))
                    if len(tmp_episodes) > 4:
                        continue
                else:
                    tmp_episodes = [ep_num]

                result.episode_numbers = tmp_episodes
                result.score += 3

            if "ep_ab_num" in named_groups:
                ep_ab_num = self._convert_number(match.group("ep_ab_num"))
                if "extra_ab_ep_num" in named_groups and match.group("extra_ab_ep_num"):
                    result.ab_episode_numbers = list(range(ep_ab_num, self._convert_number(match.group("extra_ab_ep_num")) + 1))
                    result.score += 1
                else:
                    result.ab_episode_numbers = [ep_ab_num]
                result.score += 1

            if "air_date" in named_groups:
                air_date = match.group("air_date")
                # Workaround for shows that get interpreted as 'air_date' incorrectly.
                # Shows so far are 11.22.63 and 9-1-1
                if re.sub(r"\D*", "", air_date) in ("112263", "911"):
                    continue

                try:
                    check: date = parse(air_date, fuzzy=True).date()
                    # Make sure a 20th century date isn't returned as a 21st century date
                    # 1 Year into the future (No releases should be coming out a year ahead of time, that's just insane)
                    if check > check.today() and (check - check.today()).days // 365 > 1:
                        check = check.replace(year=check.year - 100)

                    result.air_date = check
                    result.score += 1
                except Exception as error:
                    logger.debug(error)
                    continue

            if "extra_info" in named_groups:
                tmp_extra_info = match.group("extra_info")

                # Show.S04.Special or Show.S05.Part.2.Extras is almost certainly not every episode in the season
                if tmp_extra_info and cur_regex_name == "season_only" and re.search(r"([. _-]|^)(special|extra)s?\w*([. _-]|$)", tmp_extra_info, re.IGNORECASE):
                    continue
                result.extra_info = tmp_extra_info
                result.score += 1

            if "release_group" in named_groups:
                result.release_group = match.group("release_group")
                result.score += 1

            if "version" in named_groups:
                # assigns version to anime file if detected using anime regex. Non-anime regex receives -1
                version = match.group("version")
                if version:
                    result.version = version
                else:
                    result.version = 1
            else:
                result.version = -1

            matches.append(result)
            # Later patterns cover names standard/fov did not match. A series plus episode
            # numbers is enough. An air date is not: scene_sports_format can tie
            # scene_date_format and keep an event number out of the series name.
            if self._result_is_confident(result):
                break

        # Intentionally keep matches without series_name (refresh / force-update / bare SxxExx names).

        if matches:
            # pick the best match with the highest score based on placement
            best_result = max(sorted(matches, reverse=True, key=attrgetter("which_regex")), key=attrgetter("score"))

            show = None
            if best_result and best_result.series_name and not self.naming_pattern:
                # try and create a show object for this result
                show = helpers.get_show(best_result.series_name, self.try_indexers)

            # confirm passed in show object indexer id matches result show object indexer id
            if show:
                if self.show_object and show.indexerid != self.show_object.indexerid:
                    show = None
                best_result.show = show
            elif self.show_object and not show:
                best_result.show = self.show_object

            # Only allow anime matches if resolved show or specified show is anime
            best_result = self.check_anime_preferred(best_result, matches)

            # if this is a naming pattern test or result doesn't have a show object then return best result
            if not best_result.show or self.naming_pattern:
                return best_result

            # get quality
            best_result.quality = common.Quality.nameQuality(name, best_result.show.is_anime)
            best_result = self._apply_show_numbering(best_result, skip_scene_detection)

        return best_result

    def _result_is_confident(self, result):
        """True when a later regex is only a fallback for names this match already explained."""
        if result.series_name and result.season_number is not None and result.episode_numbers:
            return True
        # Absolute numbers are the anime list's own fallback. In the combined list they
        # also match no-season names that a normal pattern should still win on score.
        return bool(self.parse_method == "anime" and result.series_name and result.ab_episode_numbers)

    def _apply_show_numbering(self, best_result, skip_scene_detection=False):
        """Scene and absolute conversion shared by the regex parser and the guessit fast path."""
        if not best_result or not best_result.show:
            return best_result

        new_episode_numbers = []
        new_season_numbers = []
        new_absolute_numbers = []
        applied_exception_season = None

        # if we have an air-by-date show then get the real season/episode numbers
        if best_result.is_air_by_date:
            airdate = best_result.air_date.toordinal()
            main_db_con = db.DBConnection()
            sql_result = main_db_con.select(
                "SELECT season, episode FROM tv_episodes WHERE showid = ? and indexer = ? and airdate = ?",
                [best_result.show.indexerid, best_result.show.indexer, airdate],
            )

            season_number = None
            episode_numbers = []

            if sql_result:
                season_number = int(sql_result[0][0])
                episode_numbers = [int(sql_result[0][1])]

            if season_number is None or not episode_numbers:
                try:
                    episode_object = sickchill.indexer.episode(best_result.show, firstAired=best_result.air_date)
                    season_number = episode_object["airedSeason"]
                    episode_numbers = [episode_object["airedEpisode"]]
                except Exception as error:
                    logger.debug(error)
                    logger.warning(f"Unable to find episode with date {best_result.air_date} for show {best_result.show.name}, skipping")
                    episode_numbers = []

            for epNo in episode_numbers:
                s = season_number
                e = epNo

                if best_result.show.is_scene:
                    (s, e) = scene_numbering.get_indexer_numbering(best_result.show.indexerid, best_result.show.indexer, season_number, epNo)
                new_episode_numbers.append(e)
                new_season_numbers.append(s)

        elif best_result.show.is_anime and best_result.ab_episode_numbers and (uses_absolute_numbering(best_result.show) or best_result.season_number is None):
            # Absolute mode always converts absolute numbers. A season/episode show does too
            # when the release has no season number. An SxxExx release stays on the season branch.
            logger.debug(f"Anime numbering mode absolute for '{best_result.series_name}'; converting absolute numbers {best_result.ab_episode_numbers}")
            best_result.scene_season = scene_exceptions.get_scene_exception_by_name(best_result.series_name)[1]
            for epAbsNo in best_result.ab_episode_numbers:
                a = epAbsNo

                if best_result.show.is_scene and not skip_scene_detection:
                    a = scene_numbering.get_indexer_absolute_numbering(
                        best_result.show.indexerid, best_result.show.indexer, epAbsNo, scene_season=best_result.scene_season
                    )

                (s, e) = helpers.get_all_episodes_from_absolute_number(best_result.show, [a])

                new_absolute_numbers.append(a)
                new_episode_numbers.extend(e)
                new_season_numbers.append(s)

        elif best_result.season_number is not None and best_result.episode_numbers:
            # Season 0 with no scene-exception override keeps the historical "no conversion" path.
            exception_season = None
            if best_result.show.is_anime:
                if uses_absolute_numbering(best_result.show):
                    episode_text = "".join(f"E{episode:02d}" for episode in best_result.episode_numbers)
                    logger.debug(
                        f"Anime numbering mode absolute for '{best_result.series_name}' with no absolute numbers; "
                        f"using season/episode S{best_result.season_number:02d}{episode_text}"
                    )
                else:
                    logger.debug(f"Anime numbering mode season/episode for '{best_result.series_name}'")
                # Directory scans pass skip_scene_detection so the filename season is already the indexer season.
                if not skip_scene_detection:
                    exception_season = scene_exceptions.get_exception_season(best_result.series_name, best_result.show.indexerid)
                if exception_season is not None:
                    mode_name = "absolute" if uses_absolute_numbering(best_result.show) else "season/episode"
                    logger.debug(f"Applying scene exception season {exception_season} for '{best_result.series_name}' (anime mode: {mode_name})")
                    applied_exception_season = exception_season

            if exception_season is not None or best_result.season_number:
                # Preserve pre-scene list for multi-ep sanity (e.g. S01E01-E03 → [1,2,3]).
                release_episode_numbers = list(best_result.episode_numbers)
                # Exception season replaces the release season before scene-to-indexer mapping.
                mapping_season = exception_season if exception_season is not None else best_result.season_number

                for epNo in best_result.episode_numbers:
                    s = mapping_season
                    e = epNo

                    if best_result.show.is_scene and not skip_scene_detection:
                        (s, e) = scene_numbering.get_indexer_numbering(best_result.show.indexerid, best_result.show.indexer, mapping_season, epNo)
                    if best_result.show.is_anime:
                        a = helpers.get_absolute_number_from_season_and_episode(best_result.show, s, e)
                        if a:
                            new_absolute_numbers.append(a)

                    new_episode_numbers.append(e)
                    new_season_numbers.append(s)

                # Contiguous multi-ep in the release (E01-E03) that scene-maps to a gapped
                # set (E01,E04,E07) almost always means the filename already used indexer
                # numbering (e.g. Official shorts), not scene/DVD pack numbers.
                # Keep an applied exception season; only the episode list rolls back.
                if (
                    best_result.show.is_scene
                    and not skip_scene_detection
                    and len(release_episode_numbers) > 1
                    and self._is_contiguous(release_episode_numbers)
                    and new_episode_numbers
                    and not self._is_contiguous(new_episode_numbers)
                ):
                    logger.debug(
                        "Scene numbering mapped contiguous multi-ep {release} to non-contiguous "
                        "{converted}; keeping release episode numbers (likely already indexer order)".format(
                            release=release_episode_numbers, converted=sorted(set(new_episode_numbers))
                        )
                    )
                    new_episode_numbers = list(release_episode_numbers)
                    new_season_numbers = [mapping_season]
                    new_absolute_numbers = []

        # need to do a quick sanity check regex.  It's possible that we now have episodes
        # from more than one season (by tvdb numbering), and this is just too much
        # so we'd need to flag it.
        new_season_numbers = list(set(new_season_numbers))  # remove duplicates
        if len(new_season_numbers) > 1:
            raise InvalidNameException(
                f"Scene numbering results episodes from seasons {new_season_numbers}, (i.e. more than one) and sickchill does not support this. Sorry."
            )

        # I guess it's possible that we'd have duplicate episodes too, so let's eliminate them
        new_episode_numbers = sorted(set(new_episode_numbers))

        # maybe even duplicate absolute numbers so why not do them as well
        new_absolute_numbers = list(set(new_absolute_numbers))
        new_absolute_numbers.sort()

        if new_absolute_numbers:
            best_result.ab_episode_numbers = new_absolute_numbers

        if new_season_numbers and new_episode_numbers:
            best_result.episode_numbers = new_episode_numbers
            best_result.season_number = new_season_numbers[0]

        if applied_exception_season is not None and best_result.season_number is not None and best_result.episode_numbers:
            episode_text = "".join(f"E{episode:02d}" for episode in best_result.episode_numbers)
            logger.debug(f"Scene exception season override result: S{best_result.season_number:02d}{episode_text} for '{best_result.series_name}'")

        if best_result.show.is_scene and not skip_scene_detection:
            logger.debug(f"Converted parsed result {best_result.original_name} into {best_result}")

        return best_result

    def check_anime_preferred(self, best_result, matches):
        show = self.show_object or best_result.show
        if (best_result.show and best_result.show.is_anime and not self.show_object) or (self.show_object and self.show_object.is_anime):
            anime_matches = [x for x in matches if "anime" in x.which_regex[0]]
            if anime_matches:
                best_result_anime = max(sorted(anime_matches, reverse=True, key=attrgetter("which_regex")), key=attrgetter("score"))
                if (
                    best_result_anime
                    and best_result_anime.series_name
                    and show
                    and helpers._check_against_names(helpers.full_sanitizeSceneName(best_result_anime.series_name), show)
                ):
                    best_result_anime.show = show
                    best_result = best_result_anime

        return best_result

    @staticmethod
    def _combine_results(first: Any, second: Any, attr: str) -> Any:
        # if the first doesn't exist then return the second or nothing
        if not first:
            if not second:
                return None
            else:
                return getattr(second, attr)

        # if the second doesn't exist then return the first
        if not second:
            return getattr(first, attr)

        first_value = getattr(first, attr)
        second_value = getattr(second, attr)

        # if first_value is good use it
        if first_value is not None or (isinstance(first_value, list) and first_value):
            return first_value
        # if not use second_value (if second_value isn't set it'll just be default)
        else:
            return second_value

    @staticmethod
    def _to_unicode(obj, encoding="utf-8"):
        if isinstance(obj, bytes):
            obj = str(obj, encoding, "replace")
        return obj

    @staticmethod
    def _convert_number(org_number):
        """
        Convert org_number into an integer
        org_number: integer or representation of a number: string or str
        Try force converting to int first, on error try converting from Roman numerals
        returns integer or 0
        """

        try:
            # try forcing to int
            if org_number:
                number = int(org_number)
            else:
                number = 0

        except (TypeError, ValueError):
            # Non-decimal tokens (e.g. Part.I) fall through to Roman numerals.
            roman_to_int_map = (
                ("M", 1000),
                ("CM", 900),
                ("D", 500),
                ("CD", 400),
                ("C", 100),
                ("XC", 90),
                ("L", 50),
                ("XL", 40),
                ("X", 10),
                ("IX", 9),
                ("V", 5),
                ("IV", 4),
                ("I", 1),
            )

            roman_numeral = str(org_number).upper()
            number = 0
            index = 0

            for numeral, integer in roman_to_int_map:
                while roman_numeral[index : index + len(numeral)] == numeral:
                    number += integer
                    index += len(numeral)

        return number

    def _cache_key(self, name, skip_scene_detection=False):
        show_id = None
        anime_mode = None
        if self.show_object is not None:
            show_id = (getattr(self.show_object, "indexer", None), getattr(self.show_object, "indexerid", None))
            # Mode 1 and 2 share parse_method "anime", but numbering reads show.anime.
            anime_mode = getattr(self.show_object, "anime", None)
        return (name, show_id, self.parse_method, bool(skip_scene_detection), anime_mode)

    @staticmethod
    def _file_result_complete(result):
        if not result or not result.series_name:
            return False
        if result.air_date or result.ab_episode_numbers:
            return True
        return result.season_number is not None and bool(result.episode_numbers)

    @staticmethod
    def _directory_is_generic(dir_name, series_name):
        if _GENERIC_SEASON_DIR.fullmatch(dir_name):
            return True
        if not series_name:
            return False
        normalized = re.sub(r"[._]+", " ", dir_name).strip().lower()
        return normalized == series_name.strip().lower()

    def _needs_directory_parse(self, filename_result, dir_name):
        if not dir_name:
            return False
        if not self._file_result_complete(filename_result):
            return True
        # A finished filename inside "Season 01" does not need another regex pass.
        # A release-style parent folder still supplies the show name and group.
        return not self._directory_is_generic(dir_name, filename_result.series_name)

    def result_from_guess(self, name, guess, show):
        """Build a ParseResult from one guessit dict and the existing scene-numbering rules."""
        if not guess or show is None:
            return None

        title = guess.get("title")
        if isinstance(title, list):
            title = " ".join(str(part) for part in title)
        series_name = self.clean_series_name(str(title)) if title else None

        def as_ints(value):
            if value is None:
                return []
            values = value if isinstance(value, list) else [value]
            try:
                return [int(item) for item in values]
            except (TypeError, ValueError):
                return []

        seasons = as_ints(guess.get("season"))
        episodes = as_ints(guess.get("episode"))
        absolutes = as_ints(guess.get("absolute_episode"))
        air_date = guess.get("date")
        if hasattr(air_date, "hour"):
            air_date = air_date.date()

        season_number = None
        if len(set(seasons)) == 1:
            season_number = seasons[0]
        elif seasons:
            return None

        if season_number is not None and episodes:
            # A date inside an episode title must not turn SxxExx into an air-date show.
            air_date = None
            if not show.is_anime:
                absolutes = []
        elif air_date:
            episodes = []
            season_number = None
            absolutes = []
        elif show.is_anime and absolutes:
            episodes = []
            season_number = None
        else:
            return None

        release_group = guess.get("release_group")
        if isinstance(release_group, list):
            release_group = release_group[0] if release_group else None

        # guessit reports PROPER, REPACK, and REAL as other="Proper". _finalize reads that word from extra_info.
        others = guess.get("other")
        if not isinstance(others, list):
            others = [others]
        correction = [str(item) for item in others if str(item or "").lower() in {"proper", "repack", "real"}]

        result = ParseResult(
            name,
            series_name=series_name,
            season_number=season_number,
            episode_numbers=episodes,
            extra_info=" ".join(correction) or None,
            release_group=str(release_group) if release_group else None,
            air_date=air_date,
            ab_episode_numbers=absolutes,
            show=show,
            quality=common.Quality.nameQuality(name, show.is_anime, guess=guess),
            version=-1,
        )
        result.which_regex = ["guessit"]
        return self._apply_show_numbering(result, skip_scene_detection=False)

    def parse(self, name, cache_result=True, skip_scene_detection=False):
        name = self._to_unicode(name)

        if self.naming_pattern:
            cache_result = False

        cache_key = self._cache_key(name, skip_scene_detection)
        if cache_result:
            cached = name_parser_cache[cache_key]
            if cached:
                return cached

        # break it into parts if there are any (dirname, file name, extension)
        dir_name, filename = os.path.split(name)

        if self.filename:
            base_filename = remove_extension(filename)
        else:
            base_filename = filename

        # set up a result to use
        final_result = ParseResult(name)

        # try parsing the file name
        filename_result = self._parse_string(base_filename, skip_scene_detection)

        # use only the direct parent dir
        dir_name = os.path.basename(dir_name)

        dir_name_result = None
        if self._needs_directory_parse(filename_result, dir_name):
            dir_name_result = self._parse_string(dir_name, skip_scene_detection)

        # build the ParseResult object
        final_result.air_date = self._combine_results(filename_result, dir_name_result, "air_date")

        # anime absolute numbers
        final_result.ab_episode_numbers = self._combine_results(filename_result, dir_name_result, "ab_episode_numbers")

        # season and episode numbers
        final_result.season_number = self._combine_results(filename_result, dir_name_result, "season_number")
        final_result.episode_numbers = self._combine_results(filename_result, dir_name_result, "episode_numbers")
        final_result.scene_season = self._combine_results(filename_result, dir_name_result, "scene_season")

        # if the dirname has a release group/show name I believe it over the filename
        final_result.series_name = self._combine_results(dir_name_result, filename_result, "series_name")
        final_result.extra_info = self._combine_results(dir_name_result, filename_result, "extra_info")
        final_result.release_group = self._combine_results(dir_name_result, filename_result, "release_group")
        final_result.version = self._combine_results(dir_name_result, filename_result, "version")

        final_result.which_regex = []
        if final_result == filename_result:
            final_result.which_regex = filename_result.which_regex
            final_result.score = filename_result.score
        elif final_result == dir_name_result:
            final_result.which_regex = dir_name_result.which_regex
            final_result.score = dir_name_result.score
        else:
            final_result.score = 0
            if filename_result:
                final_result.which_regex += filename_result.which_regex
                final_result.score += filename_result.score
            if dir_name_result:
                final_result.which_regex += dir_name_result.which_regex
                final_result.score += dir_name_result.score

        final_result.show = self._combine_results(filename_result, dir_name_result, "show")
        final_result.quality = self._combine_results(filename_result, dir_name_result, "quality")

        if not final_result.show:
            raise InvalidShowException(f"Unable to match {name} to a show in your database. Parser result: {final_result}")

        # if there's no useful info in it then raise an exception
        if (
            final_result.season_number is None
            and not final_result.episode_numbers
            and final_result.air_date is None
            and not final_result.ab_episode_numbers
            and not final_result.series_name
        ):
            raise InvalidNameException(f"Unable to parse {name} to a valid episode of {final_result.show.name}. Parser result: {final_result}")

        if cache_result:
            name_parser_cache[cache_key] = final_result

        # Skip success spam for naming-pattern UI/tests (config post-processing page)
        if not self.naming_pattern:
            logger.debug(f"Parsed {name} into {final_result}")
        return final_result


class ParseResult(object):
    def __init__(
        self,
        original_name,
        series_name=None,
        season_number=None,
        episode_numbers=None,
        extra_info=None,
        release_group=None,
        air_date=None,
        ab_episode_numbers=None,
        show=None,
        score=0,
        quality=None,
        version=None,
    ):
        self.original_name = original_name

        self.series_name = series_name
        self.season_number = season_number
        if not episode_numbers:
            self.episode_numbers = []
        else:
            self.episode_numbers = episode_numbers

        if not ab_episode_numbers:
            self.ab_episode_numbers = []
        else:
            self.ab_episode_numbers = ab_episode_numbers

        if not quality:
            self.quality = common.Quality.UNKNOWN
        else:
            self.quality = quality

        self.extra_info = extra_info
        self.release_group = release_group

        self.air_date = air_date

        self.which_regex = []
        self.show: "TVShow" = show
        self.score = score

        self.version = version

        self.scene_season = None

    def __eq__(self, other):
        return other and all(
            [
                self.series_name == other.series_name,
                self.season_number == other.season_number,
                self.episode_numbers == other.episode_numbers,
                self.extra_info == other.extra_info,
                self.release_group == other.release_group,
                self.air_date == other.air_date,
                self.ab_episode_numbers == other.ab_episode_numbers,
                self.show == other.show,
                self.score == other.score,
                self.quality == other.quality,
                self.version == other.version,
            ]
        )

    def __str__(self):
        if self.series_name is not None:
            to_return = f"{self.series_name} - "
        else:
            to_return = ""
        if self.season_number is not None:
            to_return += f"S{self.season_number:02}"
        if self.episode_numbers:
            for e in self.episode_numbers:
                if e is not None:
                    to_return += f"E{e:02}"

        if self.is_air_by_date:
            to_return += f" {self.air_date}"
        if self.ab_episode_numbers:
            to_return += f" [ABS: {self.ab_episode_numbers}]"
        if self.version and self.is_anime is True:
            to_return += f" [ANIME VER: {self.version}]"

        if self.release_group:
            to_return += f" [GROUP: {self.release_group}]"

        to_return += f" [ABD: {self.is_air_by_date}] [ANIME: {self.is_anime}] [whichReg: {self.which_regex}] Score: {self.score}"

        return re.sub(r" +", " ", to_return)

    @property
    def is_air_by_date(self):
        return bool(self.air_date)

    @property
    def is_anime(self):
        return bool(self.ab_episode_numbers)


class NameParserCache(object):
    def __init__(self):
        self.lock = Lock()
        self.data = OrderedDict()
        self.max_size = 200

    def __getitem__(self, name):
        with self.lock:
            value = self.data.get(name)
            if value:
                logger.debug(f"Using cached parse result for: {name}")
            return value

    def __setitem__(self, key, value):
        with self.lock:
            self.data[key] = value
            while len(self.data) > self.max_size:
                self.data.popitem(last=False)

    def drop_show(self, indexer, indexerid):
        """Forget cached parses for this show so a numbering-mode change is parsed again."""
        with self.lock:
            stale = [
                key
                for key, result in self.data.items()
                if getattr(getattr(result, "show", None), "indexer", None) == indexer and getattr(getattr(result, "show", None), "indexerid", None) == indexerid
            ]
            for key in stale:
                del self.data[key]


name_parser_cache = NameParserCache()


class InvalidNameException(Exception):
    """The given release name is not valid"""


class InvalidShowException(Exception):
    """The given show name is not valid"""
