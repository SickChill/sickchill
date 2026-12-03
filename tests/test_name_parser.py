import datetime
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

from sickchill import common, tv
from sickchill.process.name_parser import parser
from sickchill.process.postProcessor import guessit_findit
from tests import conftest

DEBUG = os.getenv("DEBUG")
VERBOSE = os.getenv("VERBOSE")

SIMPLE_TEST_CASES = {
    "standard": {
        "Mr.Show.Name.S01E02.Source.Quality.Etc-Group": parser.ParseResult(None, "Mr Show Name", 1, [2], "Source.Quality.Etc", "Group"),
        "Show.Name.S01E02": parser.ParseResult(None, "Show Name", 1, [2]),
        "Show Name - S01E02 - My Ep Name": parser.ParseResult(None, "Show Name", 1, [2], "My Ep Name"),
        "Show.1.0.Name.S01.E03.My.Ep.Name-Group": parser.ParseResult(None, "Show 1.0 Name", 1, [3], "My.Ep.Name", "Group"),
        "Show.Name.S01E02E03.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", 1, [2, 3], "Source.Quality.Etc", "Group"),
        "Mr. Show Name - S01E02-03 - My Ep Name": parser.ParseResult(None, "Mr. Show Name", 1, [2, 3], "My Ep Name"),
        "Show.Name.S01.E02.E03": parser.ParseResult(None, "Show Name", 1, [2, 3]),
        # Three shorts in one file (Puffin Rock style Official numbering)
        "Show.Name.S01E01-E03.Ep.One.&.Ep.Two.&.Ep.Three": parser.ParseResult(None, "Show Name", 1, [1, 2, 3], "Ep.One.&.Ep.Two.&.Ep.Three"),
        "Show.Name.S01E01E02E03.Source.Quality": parser.ParseResult(None, "Show Name", 1, [1, 2, 3], "Source.Quality"),
        "Show.Name-0.2010.S01E02.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name-0 2010", 1, [2], "Source.Quality.Etc", "Group"),
        "S01E02 Ep Name": parser.ParseResult(None, None, 1, [2], "Ep Name"),
        "Show Name - S06E01 - 2009-12-20 - Ep Name": parser.ParseResult(None, "Show Name", 6, [1], "2009-12-20 - Ep Name"),
        "Show Name - S06E01 - -30-": parser.ParseResult(None, "Show Name", 6, [1], "30-"),
        "Show-Name-S06E01-720p": parser.ParseResult(None, "Show-Name", 6, [1], "720p"),
        "Show-Name-S06E01-1080i": parser.ParseResult(None, "Show-Name", 6, [1], "1080i"),
        "Show.Name.S06E01.Other.WEB-DL": parser.ParseResult(None, "Show Name", 6, [1], "Other.WEB-DL"),
        "Show.Name.S06E01 Some-Stuff Here": parser.ParseResult(None, "Show Name", 6, [1], "Some-Stuff Here"),
        "Show Name - S03E14-36! 24! 36! Hut! (1)": parser.ParseResult(None, "Show Name", 3, [14], "36! 24! 36! Hut! (1)"),
    },
    "fov": {
        "Show_Name.1x02.Source_Quality_Etc-Group": parser.ParseResult(None, "Show Name", 1, [2], "Source_Quality_Etc", "Group"),
        "Show Name 1x02": parser.ParseResult(None, "Show Name", 1, [2]),
        "Show Name 1x02 x264 Test": parser.ParseResult(None, "Show Name", 1, [2], "x264 Test"),
        "Show Name - 1x02 - My Ep Name": parser.ParseResult(None, "Show Name", 1, [2], "My Ep Name"),
        "Show_Name.1x02x03x04.Source_Quality_Etc-Group": parser.ParseResult(None, "Show Name", 1, [2, 3, 4], "Source_Quality_Etc", "Group"),
        "Show Name - 1x02-03-04 - My Ep Name": parser.ParseResult(None, "Show Name", 1, [2, 3, 4], "My Ep Name"),
        "1x02 Ep Name": parser.ParseResult(None, None, 1, [2], "Ep Name"),
        "Show-Name-1x02-720p": parser.ParseResult(None, "Show-Name", 1, [2], "720p"),
        "Show-Name-1x02-1080i": parser.ParseResult(None, "Show-Name", 1, [2], "1080i"),
        "Show Name [05x12] Ep Name": parser.ParseResult(None, "Show Name", 5, [12], "Ep Name"),
        "Show.Name.1x02.WEB-DL": parser.ParseResult(None, "Show Name", 1, [2], "WEB-DL"),
    },
    "standard_repeat": {
        "Show.Name.S01E02.S01E03.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", 1, [2, 3], "Source.Quality.Etc", "Group"),
        "Show.Name.S01E02.S01E03": parser.ParseResult(None, "Show Name", 1, [2, 3]),
        "Show Name - S01E02 - S01E03 - S01E04 - Ep Name": parser.ParseResult(None, "Show Name", 1, [2, 3, 4], "Ep Name"),
        "Show.Name.S01E02.S01E03.WEB-DL": parser.ParseResult(None, "Show Name", 1, [2, 3], "WEB-DL"),
    },
    "fov_repeat": {
        "Show.Name.1x02.1x03.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", 1, [2, 3], "Source.Quality.Etc", "Group"),
        "Show.Name.1x02.1x03": parser.ParseResult(None, "Show Name", 1, [2, 3]),
        "Show Name - 1x02 - 1x03 - 1x04 - Ep Name": parser.ParseResult(None, "Show Name", 1, [2, 3, 4], "Ep Name"),
        "Show.Name.1x02.1x03.WEB-DL": parser.ParseResult(None, "Show Name", 1, [2, 3], "WEB-DL"),
    },
    "bare": {
        "Show.Name.102.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", 1, [2], "Source.Quality.Etc", "Group"),
        "show.name.2010.123.source.quality.etc-group": parser.ParseResult(None, "show name 2010", 1, [23], "source.quality.etc", "group"),
        "show.name.2010.222.123.source.quality.etc-group": parser.ParseResult(None, "show name 2010.222", 1, [23], "source.quality.etc", "group"),
        "Show.Name.102": parser.ParseResult(None, "Show Name", 1, [2]),
        "Show.Name.01e02": parser.ParseResult(None, "Show Name", 1, [2]),
        "the.event.401.hdtv-group": parser.ParseResult(None, "the event", 4, [1], "hdtv", "group"),
        "show.name.2010.special.hdtv-blah": None,
        "show.ex-name.102.hdtv-group": parser.ParseResult(None, "show ex-name", 1, [2], "hdtv", "group"),
    },
    "stupid": {"tpz-abc102": parser.ParseResult(None, "abc", 1, [2], None, "tpz"), "tpz-abc.102": parser.ParseResult(None, "abc", 1, [2], None, "tpz")},
    "no_season": {
        "Show Name - 01 - Ep Name": parser.ParseResult(None, "Show Name", None, [1], "Ep Name"),
        "01 - Ep Name": parser.ParseResult(None, None, None, [1], "Ep Name"),
        "Show Name - 01 - Ep Name - WEB-DL": parser.ParseResult(None, "Show Name", None, [1], "Ep Name - WEB-DL"),
    },
    "no_season_general": {
        "Show.Name.E23.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", None, [23], "Source.Quality.Etc", "Group"),
        "Show Name - Episode 01 - Ep Name": parser.ParseResult(None, "Show Name", None, [1], "Ep Name"),
        "Show.Name.Part.3.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", None, [3], "Source.Quality.Etc", "Group"),
        "Show.Name.Part.1.and.Part.2.Blah-Group": parser.ParseResult(None, "Show Name", None, [1, 2], "Blah", "Group"),
        "Show.Name.Part.IV.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", None, [4], "Source.Quality.Etc", "Group"),
        "Deconstructed.E07.1080i.HDTV.DD5.1.MPEG2-TrollHD": parser.ParseResult(None, "Deconstructed", None, [7], "1080i.HDTV.DD5.1.MPEG2", "TrollHD"),
        "Show.Name.E23.WEB-DL": parser.ParseResult(None, "Show Name", None, [23], "WEB-DL"),
    },
    "no_season_multi_ep": {
        "Show.Name.E23-24.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", None, [23, 24], "Source.Quality.Etc", "Group"),
        "Show Name - Episode 01-02 - Ep Name": parser.ParseResult(None, "Show Name", None, [1, 2], "Ep Name"),
        "Show.Name.E23-24.WEB-DL": parser.ParseResult(None, "Show Name", None, [23, 24], "WEB-DL"),
    },
    "season_only": {
        "Show.Name.S02.Source.Quality.Etc-Group": parser.ParseResult(None, "Show Name", 2, [], "Source.Quality.Etc", "Group"),
        "Show Name Season 2": parser.ParseResult(None, "Show Name", 2),
        "Season 02": parser.ParseResult(None, None, 2),
    },
    "scene_date_format": {
        "Show.Name.2010.11.23.Source.Quality.Etc-Group": parser.ParseResult(
            None, "Show Name", None, [], "Source.Quality.Etc", "Group", datetime.date(2010, 11, 23)
        ),
        "Show Name - 2010.11.23": parser.ParseResult(None, "Show Name", air_date=datetime.date(2010, 11, 23)),
        "Show.Name.2010.23.11.Source.Quality.Etc-Group": parser.ParseResult(
            None, "Show Name", None, [], "Source.Quality.Etc", "Group", datetime.date(2010, 11, 23)
        ),
        "Show Name - 2010-11-23 - Ep Name": parser.ParseResult(None, "Show Name", extra_info="Ep Name", air_date=datetime.date(2010, 11, 23)),
        "2010-11-23 - Ep Name": parser.ParseResult(None, extra_info="Ep Name", air_date=datetime.date(2010, 11, 23)),
        "Show.Name.2010.11.23.WEB-DL": parser.ParseResult(None, "Show Name", None, [], "WEB-DL", None, datetime.date(2010, 11, 23)),
    },
}

ANIME_TEST_CASES = {
    "anime_SxxExx": {
        "Show Name - S01E02 - Ep Name": parser.ParseResult(None, "Show Name", 1, [2], "Ep Name"),
        "Show Name - S01E02-03 - My Ep Name": parser.ParseResult(None, "Show Name", 1, [2, 3]),
        "Show Name - S01E02": parser.ParseResult(None, "Show Name", 1, [2]),
        "Show Name - S01E02-03": parser.ParseResult(None, "Show Name", 1, [2, 3]),
    },
    "anime_bare": {
        "Show Name - 102": parser.ParseResult(None, "Show Name", ab_episode_numbers=[102], version=1),
        "[SC]_Show_Name_123": parser.ParseResult(None, "Show Name", release_group="SC", ab_episode_numbers=[123], version=1),
        "Show.Name.-.134.-.1080p.BluRay.x264.DHD": parser.ParseResult(
            None, "Show Name", ab_episode_numbers=[134], quality=common.Quality.FULLHDBLURAY, version=1
        ),
    },
}

COMBINATION_TEST_CASES = [
    ("/test/path/to/Season 02/03 - Ep Name.avi", parser.ParseResult(None, None, 2, [3], "Ep Name"), ["no_season", "season_only"]),
    (
        "Show.Name.S02.Source.Quality.Etc-Group/tpz-sn203.avi",
        parser.ParseResult(None, "Show Name", 2, [3], "Source.Quality.Etc", "Group"),
        ["stupid", "season_only"],
    ),
    ("MythBusters.S08E16.720p.HDTV.x264-aAF/aaf-mb.s08e16.720p.mkv", parser.ParseResult(None, "MythBusters", 8, [16], "720p.HDTV.x264", "aAF"), ["standard"]),
    (
        "/home/drop/storage/TV/Terminator The Sarah Connor Chronicles/Season 2/S02E06 The Tower is Tall, But the Fall is Short.mkv",
        parser.ParseResult(None, None, 2, [6], "The Tower is Tall, But the Fall is Short"),
        ["standard"],
    ),
    (
        r"/Test/TV/Jimmy Fallon/Season 2/Jimmy Fallon - 2010-12-15 - blah.avi",
        parser.ParseResult(None, "Jimmy Fallon", extra_info="blah", air_date=datetime.date(2010, 12, 15)),
        ["scene_date_format"],
    ),
    (r"/X/30 Rock/Season 4/30 Rock - 4x22 -.avi", parser.ParseResult(None, "30 Rock", 4, [22]), ["fov"]),
    ("Season 2\\Show Name - 03-04 - Ep Name.ext", parser.ParseResult(None, "Show Name", 2, [3, 4], extra_info="Ep Name"), ["no_season", "season_only"]),
    ("Season 02\\03-04-05 - Ep Name.ext", parser.ParseResult(None, None, 2, [3, 4, 5], extra_info="Ep Name"), ["no_season", "season_only"]),
]

# noinspection SpellCheckingInspection
UNICODE_TEST_CASES = [
    (
        "The.Big.Bang.Theory.2x07.The.Panty.Piñata.Polarization.720p.HDTV.x264.AC3-SHELDON.mkv",
        parser.ParseResult(None, "The.Big.Bang.Theory", 2, [7], "The.Panty.Piñata.Polarization.720p.HDTV.x264.AC3", "SHELDON"),
    ),
    (
        "The.Big.Bang.Theory.2x07.The.Panty.Piñata.Polarization.720p.HDTV.x264.AC3-SHELDON.mkv",
        parser.ParseResult(None, "The.Big.Bang.Theory", 2, [7], "The.Panty.Piñata.Polarization.720p.HDTV.x264.AC3", "SHELDON"),
    ),
]

# noinspection SpellCheckingInspection
FAILURE_CASES = ["7sins-jfcs01e09-720p-bluray-x264"]

# nameQuality must stay equal to scene_quality for these release shapes.
QUALITY_CASES = (
    ("Show.Name.S01E02.720p.HDTV.x264-GROUP", False, common.Quality.HDTV),
    ("Show.Name.S01E02.1080p.HDTV.x264-GROUP", False, common.Quality.FULLHDTV),
    ("Show.Name.S01E02.2160p.HDTV.x265-GROUP", False, common.Quality.UHD_4K_TV),
    ("Show.Name.S01E02.720p.WEB-DL.x264-GROUP", False, common.Quality.HDWEBDL),
    ("Show.Name.S01E02.1080p.WEB-DL-GROUP", False, common.Quality.FULLHDWEBDL),
    ("Show.Name.S01E02.2160p.WEB-DL.x265-GROUP", False, common.Quality.UHD_4K_WEBDL),
    ("Show.Name.S01E02.720p.BluRay.x264-GROUP", False, common.Quality.HDBLURAY),
    ("Show.Name.S01E02.1080p.BluRay.x264-GROUP", False, common.Quality.FULLHDBLURAY),
    ("Show.Name.S01E02.2160p.BluRay.x265-GROUP", False, common.Quality.UHD_4K_BLURAY),
    ("Show.Name.S01E02.720p.HDTV.DD5.1.MPEG2-GROUP", False, common.Quality.RAWHDTV),
    ("Show.Name.S01E02.1080i.HDTV.DD2.0.MPEG2-GROUP", False, common.Quality.RAWHDTV),
    ("Show.Name.S01E02.1080i.HDTV.H.264.DD2.0-GROUP", False, common.Quality.RAWHDTV),
    ("Show.Name.S01E02.PDTV.XViD-GROUP", False, common.Quality.SDTV),
    ("Show.Name.S01E02.HDTV.x264-GROUP", False, common.Quality.SDTV),
    ("Show.Name.S01E01.720p.BluRay.x264-GROUP", True, common.Quality.HDBLURAY),
)


class UnicodeTests(conftest.SickChillTestDBCase):
    """
    Test str
    """

    def __init__(self, something):
        super().__init__(something)
        super().setUp()
        self.show = tv.TVShow(1, 1, "en")
        self.show.name = "The Big Bang Theory"

    def _test_unicode(self, name, result):
        """
        Test str

        :param name:
        :param result:
        :return:
        """
        name_parser = parser.NameParser(True, show_object=self.show)
        parse_result = name_parser.parse(name)

        # this shouldn't raise an exception
        repr(str(parse_result))
        assert parse_result.extra_info == result.extra_info

    def test_unicode(self):
        """
        Test str
        """
        for name, result in UNICODE_TEST_CASES:
            self._test_unicode(name, result)


class FailureCaseTests(conftest.SickChillTestDBCase):
    """
    Test cases that should fail
    """

    @staticmethod
    def _test_name(name):
        """
        Test name

        :param name:
        :return:
        """
        name_parser = parser.NameParser(True)
        try:
            parse_result = name_parser.parse(name)
        except (parser.InvalidNameException, parser.InvalidShowException):
            return True

        if VERBOSE:
            print("Actual: ", parse_result.which_regex, parse_result)
        return False

    def test_failures(self):
        """
        Test failures
        """
        for name in FAILURE_CASES:
            assert self._test_name(name)


class ComboTests(conftest.SickChillTestDBCase):
    """
    Perform combination tests
    """

    def _test_combo(self, name, result, which_regexes):
        """
        Perform combination test

        :param name:
        :param result:
        :param which_regexes:
        :return:
        """

        if VERBOSE:
            print()
            print("Testing", name)

        name_parser = parser.NameParser(True)

        try:
            test_result = name_parser.parse(name)
        except parser.InvalidShowException:
            return False

        if DEBUG:
            print(test_result, test_result.which_regex)
            print(result, which_regexes)

        assert str(test_result) == str(result)
        for cur_regex in which_regexes:
            assert cur_regex in test_result.which_regex
        assert len(which_regexes) == len(test_result.which_regex)

    def test_combos(self):
        """
        Perform combination tests
        """
        for name, result, which_regexes in COMBINATION_TEST_CASES:
            # Normalise the paths. Converts UNIX-style paths into Windows-style
            # paths when test is run on Windows.
            self._test_combo(os.path.normpath(name), result, which_regexes)


class BasicTests(conftest.SickChillTestDBCase):
    """
    Basic name parsing tests
    """

    def __init__(self, something):
        super().__init__(something)
        super().setUp()
        self.show = tv.TVShow(1, 1, "en")

    def _test_names(self, name_parser, section, transform=None, verbose=False):
        """
        Performs a test

        :param name_parser: to use for test
        :param section:
        :param transform:
        :param verbose:
        :return:
        """

        if VERBOSE or verbose:
            print()
            print("Running", section, "tests")
        for cur_test_base in SIMPLE_TEST_CASES[section]:
            if transform:
                cur_test = transform(cur_test_base)
                name_parser.filename = cur_test
            else:
                cur_test = cur_test_base
            if VERBOSE or verbose:
                print("Testing", cur_test)

            result = SIMPLE_TEST_CASES[section][cur_test_base]

            self.show.name = result.series_name if result else None
            name_parser.show_object = self.show
            if not result:
                self.assertRaises(parser.InvalidNameException, name_parser.parse, cur_test)
                return
            else:
                result.which_regex = [section]
                test_result = name_parser.parse(cur_test)

            def print_debug():
                print(f"{cur_test}:")
                print(f"Test Result: {test_result}")
                print(f"Expected Result: {result}")

            if DEBUG or verbose:
                print_debug()

            result.score = test_result.score  # Needed so we don't have to specify expected regex score in each test case.
            assert test_result.which_regex == [section], print_debug()
            assert str(test_result) == str(result), print_debug()

    def test_standard_names(self):
        """
        Test standard names
        """
        name_parser = parser.NameParser(True)
        self._test_names(name_parser, "standard")

    def test_standard_filenames(self):
        """
        Test standard file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "standard", lambda x: x + ".avi")

    def test_standard_repeat_names(self):
        """
        Test standard repeat names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "standard_repeat")

    def test_standard_repeat_filenames(self):
        """
        Test standard repeat file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "standard_repeat", lambda x: x + ".avi")

    def test_fov_names(self):
        """
        Test fov names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "fov")

    def test_fov_filenames(self):
        """
        Test fov file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "fov", lambda x: x + ".avi")

    def test_fov_repeat_names(self):
        """
        Test fov repeat names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "fov_repeat")

    def test_fov_repeat_filenames(self):
        """
        Test fov repeat file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "fov_repeat", lambda x: x + ".avi")

    def test_stupid_names(self):
        """
        Test stupid names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "stupid")

    def test_stupid_filenames(self):
        """
        Test stupid file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "stupid", lambda x: x + ".avi")

    def test_no_s_general_names(self):
        """
        Test no season general names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "no_season_general")

    def test_no_s_general_filenames(self):
        """
        Test no season general file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "no_season_general", lambda x: x + ".avi")

    def test_no_s_multi_ep_names(self):
        """
        Test no season multi episode names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "no_season_multi_ep")

    def test_no_s_multi_ep_filenames(self):
        """
        Test no season multi episode file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "no_season_multi_ep", lambda x: x + ".avi")

    def test_s_only_names(self):
        """
        Test season only names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "season_only")

    def test_s_only_filenames(self):
        """
        Test season only file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "season_only", lambda x: x + ".avi")


class AnimeTests(conftest.SickChillTestDBCase):
    """
    Basic tests for anime
    """

    def __init__(self, something):
        super().__init__(something)
        super().setUp()
        self.show: tv.TVShow = tv.TVShow(1, 1, "en")
        self.show.paused = True
        self.show.anime = 1

    def tearDown(self):
        parser.name_parser_cache.data.clear()

    def _test_names(self, name_parser, section, transform=None, verbose=False):
        """
        Performs a test

        :param name_parser: to use for test
        :param section:
        :param transform:
        :param verbose:
        :return:
        """
        if VERBOSE or verbose:
            print()
            print("Running", section, "tests")
        for cur_test_base in ANIME_TEST_CASES[section]:
            if transform:
                cur_test = transform(cur_test_base)
                name_parser.filename = cur_test
            else:
                cur_test = cur_test_base
            if VERBOSE or verbose:
                print("Testing", cur_test)

            result = ANIME_TEST_CASES[section][cur_test_base]

            self.show.name = result.series_name if result else None
            name_parser.show_object = self.show
            if not result:
                self.assertRaises(parser.InvalidNameException, name_parser.parse, cur_test)
                return
            else:
                result.which_regex = [section]
                test_result = name_parser.parse(cur_test)

            def print_debug():
                print(f"{cur_test}:")
                print(f"Test Result: {test_result}")
                print(f"Expected Result: {result}")

            if DEBUG or verbose:
                print_debug()

            result.score = test_result.score  # Needed so we don't have to specify expected regex score in each test case.
            assert test_result.which_regex == [section], print_debug()
            assert str(test_result) == str(result), print_debug()

    def test_anime_sxxexx_filenames(self):
        """
        Test anime SxxExx file names
        """
        name_parser = parser.NameParser(parse_method="anime")
        self._test_names(name_parser, "anime_SxxExx", lambda x: x + ".avi")

    def test_anime_bare_filenames(self):
        """
        Test anime bare file names
        """
        name_parser = parser.NameParser(parse_method="anime")
        self._test_names(name_parser, "anime_bare", lambda x: x + ".avi")

    @unittest.expectedFailure
    def test_anime_bare_filenames_indirect(self):
        """
        Test anime bare file names without defining parse method
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "anime_bare", lambda x: x + ".avi")


class BasicFailedTests(conftest.SickChillTestDBCase):
    """
    Known expectedFailure cases: bare / no-season names without a reliable show
    match (and some anime-bare paths) still do not parse under NameParser defaults.
    Kept as expectedFailure so regressions that start passing can be noticed.
    """

    def __init__(self, something):
        super().__init__(something)
        super().setUp()
        self.show = tv.TVShow(1, 1, "en")

    def _test_names(self, name_parser, section, transform=None, verbose=False):
        """
        Performs a test

        :param name_parser: to use for test
        :param section:
        :param transform:
        :param verbose:
        :return:
        """
        if VERBOSE or verbose:
            print()
            print("Running", section, "tests")
        for cur_test_base in SIMPLE_TEST_CASES[section]:
            if transform:
                cur_test = transform(cur_test_base)
                name_parser.filename = cur_test
            else:
                cur_test = cur_test_base
            if VERBOSE or verbose:
                print("Testing", cur_test)

            result = SIMPLE_TEST_CASES[section][cur_test_base]

            self.show.name = result.series_name if result else None
            name_parser.show_object = self.show
            if not result:
                self.assertRaises(parser.InvalidNameException, name_parser.parse, cur_test)
                return
            else:
                result.which_regex = [section]
                test_result = name_parser.parse(cur_test)

            def print_debug():
                print(f"{cur_test}:")
                print(f"Test Result: {test_result}")
                print(f"Expected Result: {result}")

            if DEBUG or verbose:
                print_debug()

            result.score = test_result.score  # Needed so we don't have to specify expected regex score in each test case.
            assert test_result.which_regex == [section], print_debug()
            assert str(test_result) == str(result), print_debug()

    def test_no_s_names(self):
        """
        Test no season names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "no_season")

    def test_no_s_filenames(self):
        """
        Test no season file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "no_season", lambda x: x + ".avi")

    @unittest.expectedFailure
    def test_bare_names(self):
        """
        Test bare names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "bare")

    @unittest.expectedFailure
    def test_bare_filenames(self):
        """
        Test bare file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "bare", lambda x: x + ".avi")

    @unittest.skip("Not yet implemented")
    def test_combination_names(self):
        """
        Test combination names
        """

    @unittest.skip("Not trying indexer")
    def test_scene_date_fmt_names(self):
        """
        Test scene date format names
        """
        name_parser = parser.NameParser(False)
        self._test_names(name_parser, "scene_date_format")

    @unittest.skip("Not trying indexer")
    def test_scene_date_fmt_filenames(self):
        """
        Test scene date format file names
        """
        name_parser = parser.NameParser()
        self._test_names(name_parser, "scene_date_format", lambda x: x + ".avi")


class SceneMultiEpContiguousTests(unittest.TestCase):
    """Scene maps must not turn contiguous multi-ep releases into gapped indexer lists."""

    def test_is_contiguous_helper(self):
        self.assertTrue(parser.NameParser._is_contiguous([1, 2, 3]))
        self.assertTrue(parser.NameParser._is_contiguous([16, 17, 18]))
        self.assertFalse(parser.NameParser._is_contiguous([1, 4, 7]))
        self.assertFalse(parser.NameParser._is_contiguous([]))

    def test_scene_gap_keeps_release_numbering_for_three_ep_file(self):
        from unittest.mock import MagicMock, patch

        show = MagicMock()
        show.is_scene = True
        show.is_anime = False
        show.indexerid = 299994
        show.indexer = 1
        show.name = "Puffin Rock"

        # DVD/scene pack N → Official short 1 + 3*(N-1): 1→1, 2→4, 3→7
        def scene_to_indexer(_indexerid, _indexer, season, episode):
            return season, 1 + 3 * (episode - 1)

        name = "Puffin.Rock.S01E01-E03.Puffin.Practice.&.The.Shiny.Shell.&.Beach.Rescue.1080p.WEB.DL.h265"
        with (
            patch("sickchill.show.scene_numbering.get_indexer_numbering", side_effect=scene_to_indexer),
            patch("sickchill.helper.helpers.get_show", return_value=show),
        ):
            result = parser.NameParser(show_object=show, naming_pattern=False).parse(name, cache_result=False)

        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [1, 2, 3])


def _guess_show(name, anime=False):
    show = MagicMock()
    show.name = name
    show.show_name = name
    show.custom_name = ""
    show.is_anime = anime
    show.is_scene = False
    show.indexer = 1
    show.indexerid = 4242
    return show


class QualityGuessTests(unittest.TestCase):
    def test_name_quality_matches_scene_quality(self):
        for name, anime, expected in QUALITY_CASES:
            with self.subTest(name=name, anime=anime):
                scene = common.Quality.scene_quality(name, anime)
                named = common.Quality.nameQuality(name, anime)
                self.assertEqual(scene, expected, name)
                self.assertEqual(named, scene, name)


class GuessitFinditTests(unittest.TestCase):
    def test_standard_webdl_uses_regex(self):
        show = _guess_show("Show Name")
        with (
            patch("sickchill.process.name_parser.parser.helpers.get_show", return_value=show),
            patch("sickchill.process.postProcessor.guessit", side_effect=AssertionError("guessit")) as guessit_mock,
        ):
            result = guessit_findit("Show.Name.S01E02.1080p.WEB-DL.mkv")

        guessit_mock.assert_not_called()
        self.assertNotIn("guessit", result.which_regex)
        self.assertIn("standard", result.which_regex)
        self.assertEqual(result.series_name, "Show Name")
        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [2])
        self.assertEqual(result.quality, common.Quality.FULLHDWEBDL)
        self.assertIs(result.show, show)

    def test_proper_and_repack_reach_finalize(self):
        from sickchill.process.postProcessor import PostProcessor

        show = _guess_show("Show Name")
        with (
            patch("sickchill.process.name_parser.parser.helpers.get_show", return_value=show),
            patch("sickchill.process.postProcessor.guessit", side_effect=AssertionError("guessit")) as guessit_mock,
        ):
            proper = guessit_findit("Show.Name.S01E02.PROPER.1080p.WEB-DL.mkv")
            repack = guessit_findit("Show.Name.S01E02.REPACK.720p.HDTV.x264.mkv")

        guessit_mock.assert_not_called()
        for result in (proper, repack):
            self.assertNotIn("guessit", result.which_regex)
            processor = PostProcessor.__new__(PostProcessor)
            processor.is_proper = False
            processor.release_name = None
            processor._finalize(result)
            self.assertTrue(processor.is_proper)
            self.assertRegex(result.extra_info or "", r"(?i)\b(proper|repack|real)\b")

    def test_bare_season_uses_regex(self):
        show = _guess_show("Show Name")
        with (
            patch("sickchill.process.postProcessor.helpers.get_show", return_value=show),
            patch("sickchill.process.name_parser.parser.helpers.get_show", return_value=show),
        ):
            result = guessit_findit("Show.Name.S02.Source.Quality.Etc-Group")

        self.assertNotIn("guessit", result.which_regex)
        self.assertIn("season_only", result.which_regex)
        self.assertEqual(result.season_number, 2)
        self.assertEqual(result.episode_numbers, [])
        self.assertEqual(result.series_name, "Show Name")

    def test_year_in_release_matches_the_year_bearing_show(self):
        dig_2015 = _guess_show("Dig")
        dig_2026 = _guess_show("Dig (2026)")
        dig_2026.indexerid = 2026

        def get_show(name, try_indexers=False):
            if name == "Dig 2026":
                return dig_2026
            if name == "Dig":
                return dig_2015
            return None

        with (
            patch("sickchill.process.name_parser.parser.helpers.get_show", side_effect=get_show),
            patch("sickchill.process.postProcessor.guessit", side_effect=AssertionError("guessit")) as guessit_mock,
        ):
            result = guessit_findit("Dig.2026.S01E01.REPACK.1080p.WEB.H264-GROUP.mkv")

        guessit_mock.assert_not_called()
        self.assertIs(result.show, dig_2026)
        self.assertEqual(result.series_name, "Dig 2026")
        self.assertNotIn("guessit", result.which_regex)
        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [1])

    def test_country_in_release_matches_the_country_show(self):
        base = _guess_show("Whose Line is it Anyway")
        us_show = _guess_show("Whose Line is it Anyway US")
        us_show.indexerid = 1998

        def get_show(name, try_indexers=False):
            if name == "Whose Line is it Anyway US":
                return us_show
            if name == "Whose Line is it Anyway":
                return base
            return None

        with (
            patch("sickchill.process.name_parser.parser.helpers.get_show", side_effect=get_show),
            patch("sickchill.process.postProcessor.guessit", side_effect=AssertionError("guessit")) as guessit_mock,
        ):
            result = guessit_findit("Whose.Line.is.it.Anyway.US.S01E01.720p.WEB.mkv")

        guessit_mock.assert_not_called()
        self.assertIs(result.show, us_show)
        self.assertEqual(result.series_name, "Whose Line is it Anyway US")
        self.assertNotIn("guessit", result.which_regex)
        self.assertEqual(result.season_number, 1)
        self.assertEqual(result.episode_numbers, [1])

    def test_release_without_year_matches_the_bare_title(self):
        dig = _guess_show("Dig")
        seen = []

        def get_show(name, try_indexers=False):
            seen.append(name)
            return dig if name == "Dig" else None

        with (
            patch("sickchill.process.name_parser.parser.helpers.get_show", side_effect=get_show),
            patch("sickchill.process.postProcessor.guessit", side_effect=AssertionError("guessit")) as guessit_mock,
        ):
            result = guessit_findit("Dig.S01E01.1080p.WEB.H264-GROUP.mkv")

        guessit_mock.assert_not_called()
        self.assertEqual(seen, ["Dig"])
        self.assertIs(result.show, dig)
        self.assertNotIn("guessit", result.which_regex)

    def test_unmatched_year_falls_back_to_the_bare_title(self):
        dig = _guess_show("Dig")
        seen = []

        def get_show(name, try_indexers=False):
            seen.append(name)
            return dig if name == "Dig" else None

        with (
            patch("sickchill.process.name_parser.parser.helpers.get_show", side_effect=get_show),
            patch("sickchill.process.postProcessor.helpers.get_show", side_effect=get_show),
        ):
            result = guessit_findit("Dig.1999.S01E01.1080p.WEB.H264-GROUP.mkv")

        self.assertEqual(seen, ["Dig 1999", "Dig 1999", "Dig"])
        self.assertIs(result.show, dig)
        self.assertEqual(result.which_regex, ["guessit"])
        self.assertEqual(result.series_name, "Dig")

    def test_guessit_fallback_tries_country_and_year_before_the_bare_title(self):
        seen = []

        def get_show(name, try_indexers=False):
            seen.append(name)

        with (
            patch.object(parser.NameParser, "parse", side_effect=parser.InvalidShowException("no unique show")),
            patch("sickchill.process.postProcessor.helpers.get_show", side_effect=get_show),
        ):
            result = guessit_findit("Show.Name.UK.2020.S01E01.720p.mkv")

        self.assertIsNone(result)
        self.assertEqual(seen, ["Show Name GB 2020", "Show Name 2020", "Show Name GB", "Show Name"])

    def test_anime_absolute_uses_regex(self):
        show = _guess_show("Show Name", anime=True)
        with (
            patch("sickchill.process.postProcessor.helpers.get_show", return_value=show),
            patch("sickchill.process.name_parser.parser.helpers.get_show", return_value=show),
            patch("sickchill.process.name_parser.parser.helpers._check_against_names", return_value=True),
            patch(
                "sickchill.process.name_parser.parser.scene_exceptions.get_scene_exception_by_name",
                return_value=(show.indexerid, None),
            ),
            patch(
                "sickchill.process.name_parser.parser.helpers.get_all_episodes_from_absolute_number",
                return_value=(1, [123]),
            ),
        ):
            result = guessit_findit("[SC]_Show_Name_123.mkv")

        self.assertNotIn("guessit", result.which_regex)
        self.assertTrue(any("anime" in regex_name for regex_name in result.which_regex))
        self.assertEqual(result.ab_episode_numbers, [123])


class AirDateScanTests(unittest.TestCase):
    def test_sports_event_number_is_not_part_of_the_series_name(self):
        result = parser.NameParser()._parse_string("UFC.246.2020.01.18.720p.HDTV.x264-GROUP")
        self.assertEqual(result.which_regex, ["scene_sports_format"])
        self.assertEqual(result.series_name, "UFC")
        self.assertEqual(result.air_date, datetime.date(2020, 1, 18))

    def test_plain_air_date_stays_on_scene_date_format(self):
        result = parser.NameParser()._parse_string("Show.Name.2010.11.23.Source.Quality.Etc-Group")
        self.assertEqual(result.which_regex, ["scene_date_format"])
        self.assertEqual(result.series_name, "Show Name")
        self.assertEqual(result.air_date, datetime.date(2010, 11, 23))


class SceneExceptionStartupTests(unittest.TestCase):
    """Naming samples must not query scene_exceptions before cache.db exists."""

    def test_matching_show_name_skips_scene_exception_table(self):
        from sickchill.helper import helpers
        from sickchill.show.naming import TVShow as SampleShow

        show = SampleShow()
        show.anime = 1
        with patch("sickchill.show.scene_exceptions.get_scene_exceptions", side_effect=AssertionError("scene_exceptions")):
            self.assertTrue(helpers._check_against_names(helpers.full_sanitizeSceneName(show.name), show))

    def test_unmatched_name_skips_table_before_shows_load(self):
        from sickchill.helper import helpers
        from sickchill.show.naming import TVShow as SampleShow

        show = SampleShow()
        with (
            patch("sickchill.helper.helpers.settings.show_list", []),
            patch("sickchill.show.scene_exceptions.get_scene_exceptions", side_effect=AssertionError("scene_exceptions")),
        ):
            self.assertFalse(helpers._check_against_names("other name", show))

    def test_unmatched_name_uses_scene_exceptions_after_shows_load(self):
        from sickchill.helper import helpers
        from sickchill.show.naming import TVShow as SampleShow

        show = SampleShow()
        with (
            patch("sickchill.helper.helpers.settings.show_list", [show]),
            patch("sickchill.show.scene_exceptions.get_scene_exceptions", return_value=["Alternate Title"]) as query,
        ):
            self.assertTrue(helpers._check_against_names(helpers.full_sanitizeSceneName("Alternate Title"), show))
            query.assert_called_once_with(show.indexerid, season=-1)

    def test_other_season_does_not_match_show_name_alone(self):
        from sickchill.helper import helpers
        from sickchill.show.naming import TVShow as SampleShow

        show = SampleShow()
        with (
            patch("sickchill.helper.helpers.settings.show_list", [show]),
            patch("sickchill.show.scene_exceptions.get_scene_exceptions", return_value=[]) as query,
        ):
            self.assertFalse(helpers._check_against_names(helpers.full_sanitizeSceneName(show.name), show, season=2))
            query.assert_called_once_with(show.indexerid, season=2)

    def test_anime_naming_sample_parse_does_not_query_scene_exceptions(self):
        from sickchill.show.naming import TVShow as SampleShow

        show = SampleShow()
        show.anime = 1
        name = "Show.Name.003.HDTV.XviD-SICKCHILL"
        with (
            patch("sickchill.helper.helpers.settings.show_list", []),
            patch("sickchill.show.scene_exceptions.get_scene_exceptions", side_effect=AssertionError("scene_exceptions")),
        ):
            result = parser.NameParser(name, show_object=show, naming_pattern=True).parse(name)

        self.assertEqual(result.show, show)
        self.assertEqual(result.series_name, "Show Name")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        SUITE = unittest.TestLoader().loadTestsFromName("name_parser_tests.BasicTests.test_" + sys.argv[1])
        unittest.TextTestRunner(verbosity=2).run(SUITE)
    else:
        SUITE = unittest.TestLoader().loadTestsFromTestCase(BasicTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(ComboTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(UnicodeTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(FailureCaseTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(AnimeTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(SceneMultiEpContiguousTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(QualityGuessTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(GuessitFinditTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(SceneExceptionStartupTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)

    SUITE = unittest.TestLoader().loadTestsFromTestCase(AirDateScanTests)
    unittest.TextTestRunner(verbosity=2).run(SUITE)
