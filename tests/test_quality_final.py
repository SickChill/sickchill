"""Preferred and Allowed qualities are final once an episode has one."""

import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sickchill import db, settings
from sickchill.common import DOWNLOADED, SNATCHED, SNATCHED_BEST, SNATCHED_PROPER, WANTED, Overview, Quality
from sickchill.helper.network_timezones import sc_now, sc_today
from sickchill.process.postProcessor import PostProcessor
from sickchill.providers.result_classes import Proper
from sickchill.search.properFinder import ProperFinder
from sickchill.search.search import is_final_result, is_first_best_match, wanted_episodes
from sickchill.search.searchBacklog import BacklogSearcher
from sickchill.show.History import History
from sickchill.show.name_cache import add_name
from sickchill.tv import TVShow
from tests import conftest


def _show(indexer_id, allowed, preferred=()):
    show = TVShow(1, indexer_id, "en")
    show.name = f"Quality Final {indexer_id}"
    show.quality = Quality.combineQualities(list(allowed), list(preferred))
    show.save_to_db()
    return show


def _episode(show, status, quality=None):
    episode = show.get_episode(1, 1)
    episode.name = "Pilot"
    episode.airdate = sc_today() - datetime.timedelta(days=2)
    episode.status = status if quality is None else Quality.compositeStatus(status, quality)
    episode.save_to_db()
    return episode


def _result(show, quality):
    episode = SimpleNamespace(show=show)
    return SimpleNamespace(name="Show.S01E01", quality=quality, episodes=[episode])


class WantEpisodeFinalQualityTests(conftest.SickChillTestDBCase):
    def test_downloaded_preferred_rejects_higher_preferred(self):
        show = _show(9401, [Quality.HDTV], [Quality.FULLHDTV, Quality.FULLHDWEBDL, Quality.FULLHDBLURAY])
        _episode(show, DOWNLOADED, Quality.FULLHDTV)

        self.assertFalse(show.want_episode(1, 1, Quality.FULLHDWEBDL))
        self.assertFalse(show.want_episode(1, 1, Quality.FULLHDBLURAY))
        self.assertTrue(show.want_episode(1, 1, Quality.FULLHDWEBDL, manual_search=True))

    def test_snatched_best_preferred_rejects_higher_preferred(self):
        show = _show(9402, [Quality.HDTV], [Quality.FULLHDTV, Quality.FULLHDBLURAY])
        _episode(show, SNATCHED_BEST, Quality.FULLHDTV)

        self.assertFalse(show.want_episode(1, 1, Quality.FULLHDBLURAY))
        self.assertTrue(show.want_episode(1, 1, Quality.FULLHDBLURAY, manual_search=True))

    def test_snatched_and_proper_preferred_are_final(self):
        show = _show(9403, [Quality.HDTV], [Quality.FULLHDTV, Quality.FULLHDWEBDL])
        _episode(show, SNATCHED, Quality.FULLHDTV)
        self.assertFalse(show.want_episode(1, 1, Quality.FULLHDWEBDL))

        _episode(show, SNATCHED_PROPER, Quality.FULLHDTV)
        self.assertFalse(show.want_episode(1, 1, Quality.FULLHDWEBDL))

    def test_empty_preferred_rejects_higher_allowed(self):
        show = _show(9404, [Quality.HDWEBDL, Quality.FULLHDWEBDL])
        _episode(show, DOWNLOADED, Quality.HDWEBDL)

        self.assertFalse(show.want_episode(1, 1, Quality.FULLHDWEBDL))
        self.assertTrue(show.want_episode(1, 1, Quality.FULLHDWEBDL, manual_search=True))
        self.assertEqual(show.get_overview(Quality.compositeStatus(DOWNLOADED, Quality.HDWEBDL)), Overview.GOOD)

    def test_preferred_still_replaces_lower_allowed(self):
        show = _show(9405, [Quality.FULLHDBLURAY], [Quality.HDWEBDL])
        _episode(show, DOWNLOADED, Quality.FULLHDBLURAY)

        self.assertTrue(show.want_episode(1, 1, Quality.HDWEBDL))

    def test_allowed_with_preferred_entries_still_accepts_preferred(self):
        show = _show(9406, [Quality.HDTV, Quality.HDWEBDL], [Quality.FULLHDTV])
        _episode(show, DOWNLOADED, Quality.HDTV)

        self.assertTrue(show.want_episode(1, 1, Quality.FULLHDTV))
        self.assertFalse(show.want_episode(1, 1, Quality.HDWEBDL))

    def test_wanted_accepts_allowed_and_preferred(self):
        show = _show(9407, [Quality.HDTV], [Quality.FULLHDTV])
        _episode(show, WANTED)

        self.assertTrue(show.want_episode(1, 1, Quality.HDTV))
        self.assertTrue(show.want_episode(1, 1, Quality.FULLHDTV))


class SearchFinalQualityTests(conftest.SickChillTestDBCase):
    def test_empty_preferred_search_helpers_treat_allowed_as_best(self):
        show = _show(9411, [Quality.HDWEBDL, Quality.FULLHDWEBDL])
        _episode(show, DOWNLOADED, Quality.HDWEBDL)

        self.assertTrue(is_final_result(_result(show, Quality.HDWEBDL)))
        self.assertTrue(is_final_result(_result(show, Quality.FULLHDWEBDL)))
        self.assertFalse(is_first_best_match(_result(show, Quality.HDWEBDL)))
        self.assertEqual(wanted_episodes(show, datetime.date.min), [])
        self.assertEqual(BacklogSearcher._get_segments(show, datetime.date.min), {})

    def test_preferred_episode_is_not_searched_again(self):
        show = _show(9412, [Quality.HDTV], [Quality.FULLHDTV, Quality.FULLHDBLURAY])
        _episode(show, DOWNLOADED, Quality.FULLHDTV)

        self.assertTrue(is_final_result(_result(show, Quality.FULLHDTV)))
        self.assertTrue(is_first_best_match(_result(show, Quality.FULLHDTV)))
        self.assertFalse(is_final_result(_result(show, Quality.HDTV)))
        self.assertEqual(wanted_episodes(show, datetime.date.min), [])
        self.assertEqual(BacklogSearcher._get_segments(show, datetime.date.min), {})
        self.assertEqual(show.get_overview(Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV)), Overview.GOOD)

    def test_allowed_episode_with_preferred_list_is_still_searched(self):
        show = _show(9413, [Quality.HDTV], [Quality.FULLHDTV])
        _episode(show, DOWNLOADED, Quality.HDTV)

        wanted = wanted_episodes(show, datetime.date.min)
        segments = BacklogSearcher._get_segments(show, datetime.date.min)

        self.assertEqual([(episode.season, episode.episode) for episode in wanted], [(1, 1)])
        self.assertEqual([(episode.season, episode.episode) for episode in segments[1]], [(1, 1)])
        self.assertEqual(show.get_overview(Quality.compositeStatus(DOWNLOADED, Quality.HDTV)), Overview.QUAL)


class PostProcessorFinalQualityTests(conftest.SickChillTestDBCase):
    def _processor(self, proper=False):
        processor = PostProcessor(__file__)
        processor.is_proper = proper
        processor.in_history = False
        processor.is_priority = False
        return processor

    def _episode_object(self, show, status, quality):
        episode = MagicMock()
        episode.show = show
        episode.status = Quality.compositeStatus(status, quality)
        return episode

    def test_higher_preferred_is_not_priority_when_preferred_is_already_downloaded(self):
        show = SimpleNamespace(quality=Quality.combineQualities([Quality.HDTV], [Quality.FULLHDTV, Quality.FULLHDBLURAY]))
        episode = self._episode_object(show, DOWNLOADED, Quality.FULLHDTV)

        self.assertFalse(self._processor()._is_priority(episode, Quality.FULLHDBLURAY))
        tagged = self._processor(proper=True)
        tagged.release_name = "Show.S01E01.PROPER.1080p.HDTV.x264-OTHER"
        self.assertTrue(tagged._is_priority(episode, Quality.FULLHDTV))
        self.assertFalse(tagged._is_priority(episode, Quality.HDTV))

    def test_higher_allowed_is_not_priority_when_preferred_is_empty(self):
        show = SimpleNamespace(quality=Quality.combineQualities([Quality.HDWEBDL, Quality.FULLHDWEBDL], []))
        episode = self._episode_object(show, DOWNLOADED, Quality.HDWEBDL)

        self.assertFalse(self._processor()._is_priority(episode, Quality.FULLHDWEBDL))

    def test_megusta_proper_matches_prior_release_name(self):
        from sickchill.helper import helpers

        prior = "The.Institute.2025.S02E04.1080p.HEVC.x265-MeGusta"
        proper = "The.Institute.2025.S02E04.PROPER.1080p.HEVC.x265-MeGusta"
        self.assertTrue(helpers.proper_matches_prior_release(proper, prior))
        self.assertFalse(helpers.proper_matches_prior_release("The.Institute.2025.S02E04.PROPER.1080p.HEVC.x265-OTHER", prior))
        self.assertFalse(helpers.proper_matches_prior_release("The.Institute.2025.S02E04.PROPER.1080p.H264.x264-MeGusta", prior))
        self.assertTrue(
            helpers.proper_matches_prior_release(
                "The.Institute.2025.S02E04.REPACK.1080p.HEVC.x265-MeGusta",
                "The.Institute.2025.S02E04.PROPER.1080p.HEVC.x265-MeGusta",
            )
        )
        self.assertFalse(helpers.proper_matches_prior_release(proper, proper))
        self.assertTrue(helpers.proper_matches_prior_release(proper, "", prior_group="MeGusta", quality=Quality.FULLHDTV, prior_quality=Quality.FULLHDTV))
        self.assertFalse(helpers.proper_matches_prior_release(proper, "", prior_group="OTHER", quality=Quality.FULLHDTV, prior_quality=Quality.FULLHDTV))
        self.assertFalse(helpers.proper_matches_prior_release(proper, "", quality=Quality.FULLHDTV, prior_quality=Quality.FULLHDTV))
        self.assertFalse(helpers.proper_matches_prior_release(proper.replace("1080p", "720p"), prior))
        pending_upgrade = "The.Institute.2025.S02E04.1080p.HEVC.x265-OTHER"
        pending_proper = "The.Institute.2025.S02E04.PROPER.1080p.HEVC.x265-OTHER"
        self.assertTrue(helpers.proper_matches_prior_release(pending_proper, pending_upgrade, prior_group="MeGusta"))
        self.assertFalse(helpers.proper_matches_prior_release(proper, pending_upgrade, prior_group="MeGusta"))

    def test_preferred_upgrade_from_allowed_stays_priority_when_snatched(self):
        show = SimpleNamespace(quality=Quality.combineQualities([Quality.HDTV], [Quality.FULLHDTV]))
        episode = self._episode_object(show, SNATCHED_BEST, Quality.FULLHDTV)

        self.assertTrue(self._processor()._is_priority(episode, Quality.FULLHDTV))


class ProperReplacementTests(conftest.SickChillTestDBCase):
    prior = "The.Institute.2025.S02E04.1080p.HEVC.x265-MeGusta"
    proper = "The.Institute.2025.S02E04.PROPER.1080p.HEVC.x265-MeGusta"

    def setUp(self):
        super().setUp()
        self._old_require_words = settings.REQUIRE_WORDS
        settings.REQUIRE_WORDS = ""

    def tearDown(self):
        settings.REQUIRE_WORDS = self._old_require_words
        super().tearDown()

    def _prepare(self, indexer_id, status):
        show = TVShow(1, indexer_id, "en")
        show.name = f"The Institute {indexer_id}"
        show.quality = Quality.combineQualities([Quality.HDTV], [Quality.FULLHDTV])
        show.save_to_db()
        settings.show_list = [show]
        add_name(show.name, indexer_id)
        self.prior = f"The.Institute.{indexer_id}.S02E04.1080p.HEVC.x265-MeGusta"
        self.proper = f"The.Institute.{indexer_id}.S02E04.PROPER.1080p.HEVC.x265-MeGusta"
        episode = show.get_episode(2, 4)
        episode.name = "Episode"
        episode.airdate = sc_today()
        episode.status = Quality.compositeStatus(status, Quality.FULLHDTV)
        episode.release_name = self.prior
        episode.release_group = "MeGusta"
        episode.save_to_db()
        History()._log_history_item(
            Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV),
            indexer_id,
            2,
            4,
            Quality.FULLHDTV,
            self.prior,
            "Fake",
            -1,
        )
        return show, episode

    def _found(self, show, name):
        provider = SimpleNamespace(name="Fake", find_propers=lambda search_date=None: [Proper(name, "http://example/p", sc_now(), show)])
        return [item.name for item in ProperFinder()._get_propers(providers=[provider])]

    def test_proper_finder_accepts_matching_proper_for_downloaded_and_snatched_best(self):
        show, _episode_object = self._prepare(9501, DOWNLOADED)
        self.assertEqual(self._found(show, self.proper), [self.proper])

        show, _episode_object = self._prepare(9502, SNATCHED_BEST)
        self.assertEqual(self._found(show, self.proper), [self.proper])

    def test_proper_finder_rejects_other_group_and_codec(self):
        show, _episode_object = self._prepare(9503, DOWNLOADED)
        self.assertEqual(self._found(show, self.proper.replace("MeGusta", "OTHER")), [])
        self.assertEqual(self._found(show, self.proper.replace("HEVC.x265", "H264.x264")), [])

    def test_proper_finder_rejects_unknown_prior_group(self):
        show, episode = self._prepare(9512, DOWNLOADED)
        episode.release_name = ""
        episode.release_group = ""
        episode.save_to_db()
        db.DBConnection().action("DELETE FROM history WHERE showid = ?", [show.indexerid])
        History()._log_history_item(
            Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV),
            show.indexerid,
            2,
            4,
            Quality.FULLHDTV,
            "",
            "Fake",
            -1,
        )
        self.assertEqual(self._found(show, self.proper), [])

    def test_repack_of_existing_proper_is_accepted(self):
        show, episode = self._prepare(9504, SNATCHED_PROPER)
        episode.release_name = self.proper
        episode.save_to_db()
        History()._log_history_item(
            Quality.compositeStatus(SNATCHED_PROPER, Quality.FULLHDTV),
            show.indexerid,
            2,
            4,
            Quality.FULLHDTV,
            self.proper,
            "Fake",
            -1,
        )
        repack = self.proper.replace("PROPER", "REPACK")
        self.assertEqual(self._found(show, repack), [repack])

    def test_identical_proper_is_not_snatched_again(self):
        show, episode = self._prepare(9505, SNATCHED_PROPER)
        episode.release_name = self.proper
        episode.status = Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV)
        episode.save_to_db()
        History()._log_history_item(
            Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV),
            show.indexerid,
            2,
            4,
            Quality.FULLHDTV,
            self.proper,
            "Fake",
            -1,
        )
        proper = Proper(self.proper, "http://example/p", sc_now(), show)
        proper.indexerid = show.indexerid
        proper.season = 2
        proper.episode = 4
        proper.quality = Quality.FULLHDTV
        proper.history_resources = {(2, 4): self.proper}
        proper.provider = SimpleNamespace(get_result=lambda episodes, url: None)
        with patch("sickchill.search.properFinder.snatch_episode") as snatch:
            ProperFinder()._download_propers([proper])
        snatch.assert_not_called()

    def test_proper_after_repack_is_not_snatched_again(self):
        show, episode = self._prepare(9508, DOWNLOADED)
        repack = self.proper.replace("PROPER", "REPACK")
        episode.release_name = repack
        episode.save_to_db()
        for resource in (self.proper, repack):
            History()._log_history_item(
                Quality.compositeStatus(DOWNLOADED, Quality.FULLHDTV),
                show.indexerid,
                2,
                4,
                Quality.FULLHDTV,
                resource,
                "Fake",
                -1,
            )
        proper = Proper(self.proper, "http://example/p", sc_now(), show)
        proper.indexerid = show.indexerid
        proper.season = 2
        proper.episode = 4
        proper.quality = Quality.FULLHDTV
        proper.history_resources = {(2, 4): repack}
        proper.provider = SimpleNamespace(get_result=lambda episodes, url: None)
        with patch("sickchill.search.properFinder.snatch_episode") as snatch:
            ProperFinder()._download_propers([proper])
        snatch.assert_not_called()

    def test_want_episode_accepts_matching_proper_and_rejects_higher_preferred(self):
        show, _episode_object = self._prepare(9506, DOWNLOADED)
        old = settings.DOWNLOAD_PROPERS
        settings.DOWNLOAD_PROPERS = True
        try:
            self.assertTrue(show.want_episode(2, 4, Quality.FULLHDTV, release_name=self.proper))
            self.assertFalse(show.want_episode(2, 4, Quality.FULLHDWEBDL, release_name=self.prior.replace("1080p.HEVC.x265", "1080p.WEB-DL")))
            self.assertFalse(show.want_episode(2, 4, Quality.FULLHDTV, release_name=self.proper.replace("MeGusta", "OTHER")))
        finally:
            settings.DOWNLOAD_PROPERS = old

    def test_post_processor_replaces_final_quality_with_matching_proper(self):
        import os
        import tempfile

        show, episode = self._prepare(9507, DOWNLOADED)
        with tempfile.TemporaryDirectory() as folder:
            show_dir = os.path.join(folder, show.name)
            incoming_dir = os.path.join(folder, show.name + " incoming")
            os.makedirs(show_dir)
            os.makedirs(incoming_dir)
            show.location = show_dir
            show.save_to_db()
            existing = os.path.join(show_dir, self.prior + ".mkv")
            incoming = os.path.join(incoming_dir, self.proper + ".mkv")
            with open(existing, "wb") as handle:
                handle.write(b"old-file")
            with open(incoming, "wb") as handle:
                handle.write(b"proper-file-bytes")
            episode.location = existing
            episode.save_to_db()

            def load_episode(episode_object, season, episode_number, allow_indexer=True, db_row=None):
                episode_object.load_from_db(season, episode_number, row=db_row)

            with patch("sickchill.tv.TVEpisode.specify_episode", load_episode):
                show.flush_episodes()
                processor = PostProcessor(incoming, release_name=self.proper, process_method="copy")
                self.assertTrue(processor.process(), processor.failure_reason)
            row = db.DBConnection().select("SELECT status, release_name FROM tv_episodes WHERE showid = ? AND season = 2 AND episode = 4", [show.indexerid])
            status, _quality = Quality.splitCompositeStatus(int(row[0]["status"]))
            self.assertEqual(status, DOWNLOADED)
            self.assertIn("PROPER", (row[0]["release_name"] or "").upper())

    def _process_folder_proper(self, indexer_id, group):
        import os
        import tempfile

        show, episode = self._prepare(indexer_id, DOWNLOADED)
        folder_name = self.proper if group == "MeGusta" else self.proper.replace("MeGusta", group)
        file_name = self.prior.lower() + ".mkv"
        with tempfile.TemporaryDirectory() as folder:
            show_dir = os.path.join(folder, show.name)
            incoming_dir = os.path.join(folder, folder_name)
            os.makedirs(show_dir)
            os.makedirs(incoming_dir)
            show.location = show_dir
            show.save_to_db()
            existing = os.path.join(show_dir, self.prior + ".mkv")
            incoming = os.path.join(incoming_dir, file_name)
            with open(existing, "wb") as handle:
                handle.write(b"old-file")
            with open(incoming, "wb") as handle:
                handle.write(b"proper-file-bytes")
            episode.location = existing
            episode.save_to_db()

            def load_episode(episode_object, season, episode_number, allow_indexer=True, db_row=None):
                episode_object.load_from_db(season, episode_number, row=db_row)

            with patch("sickchill.tv.TVEpisode.specify_episode", load_episode):
                show.flush_episodes()
                processor = PostProcessor(incoming, process_method="copy")
                processed = processor.process()
            row = db.DBConnection().select("SELECT release_name FROM tv_episodes WHERE showid = ? AND season = 2 AND episode = 4", [show.indexerid])
            history = db.DBConnection().select(
                "SELECT resource FROM history WHERE showid = ? AND season = 2 AND episode = 4",
                [show.indexerid],
            )
            self._last_folder_show = show
            self._last_folder_history = " ".join(row["resource"] or "" for row in history)
            return processed, processor.failure_reason, row[0]["release_name"] if row else ""

    def test_parent_folder_proper_is_not_snatched_again(self):
        processed, reason, release_name = self._process_folder_proper(9511, "MeGusta")
        self.assertTrue(processed, reason)
        self.assertIn("PROPER", (release_name or "").upper())
        self.assertIn("PROPER", (self._last_folder_history or "").upper())
        show = self._last_folder_show
        proper = Proper(self.proper, "http://example/p", sc_now(), show)
        proper.indexerid = show.indexerid
        proper.season = 2
        proper.episode = 4
        proper.quality = Quality.FULLHDTV
        proper.provider = SimpleNamespace(get_result=lambda episodes, url: None)
        with patch("sickchill.search.properFinder.snatch_episode") as snatch:
            ProperFinder()._download_propers([proper])
        snatch.assert_not_called()
        repack = self.proper.replace("PROPER", "REPACK")
        self.assertEqual(self._found(show, repack), [repack])

    def test_parent_folder_proper_replaces_final_quality(self):
        processed, reason, release_name = self._process_folder_proper(9509, "MeGusta")
        self.assertTrue(processed, reason)
        self.assertIn("PROPER", (release_name or "").upper())

    def test_parent_folder_proper_from_another_group_still_replaces_final_quality(self):
        processed, reason, release_name = self._process_folder_proper(9510, "OTHER")
        self.assertTrue(processed, reason)
        self.assertIn("PROPER", (release_name or "").upper())

    def _process_equal_size(self, indexer_id, incoming_name=None, payload=b"same-bytes"):
        import os
        import tempfile

        show, episode = self._prepare(indexer_id, DOWNLOADED)
        show.quality = Quality.combineQualities([Quality.HDTV], [Quality.FULLHDTV, Quality.FULLHDBLURAY])
        show.save_to_db()
        incoming_name = incoming_name or self.prior
        with tempfile.TemporaryDirectory() as folder:
            show_dir = os.path.join(folder, show.name)
            incoming_dir = os.path.join(folder, show.name + " incoming")
            os.makedirs(show_dir)
            os.makedirs(incoming_dir)
            show.location = show_dir
            show.save_to_db()
            existing = os.path.join(show_dir, self.prior + ".mkv")
            incoming = os.path.join(incoming_dir, incoming_name + ".mkv")
            with open(existing, "wb") as handle:
                handle.write(payload)
            with open(incoming, "wb") as handle:
                handle.write(payload)
            episode.location = existing
            episode.save_to_db()

            def load_episode(episode_object, season, episode_number, allow_indexer=True, db_row=None):
                episode_object.load_from_db(season, episode_number, row=db_row)

            with patch("sickchill.tv.TVEpisode.specify_episode", load_episode):
                show.flush_episodes()
                processor = PostProcessor(incoming, release_name=incoming_name, process_method="move")
                processed = processor.process()
            remaining = os.path.isfile(existing)
            source_left = os.path.isfile(incoming)
            with open(existing, "rb") as handle:
                existing_bytes = handle.read()
            return processed, processor.failure_reason, remaining, source_left, existing_bytes

    def test_equal_size_higher_quality_does_not_succeed_against_final_quality(self):
        self._prepare(9513, DOWNLOADED)
        incoming = self.prior.replace("1080p.HEVC.x265", "1080p.BluRay.x265")
        processed, reason, remaining, source_left, existing_bytes = self._process_equal_size(9513, incoming)
        self.assertFalse(processed)
        self.assertIn("final", (reason or "").lower())
        self.assertTrue(remaining)
        self.assertTrue(source_left)
        self.assertEqual(existing_bytes, b"same-bytes")

    def test_equal_size_same_quality_duplicate_still_succeeds(self):
        processed, reason, remaining, _source_left, existing_bytes = self._process_equal_size(9514)
        self.assertTrue(processed, reason)
        self.assertTrue(remaining)
        self.assertEqual(existing_bytes, b"same-bytes")

    def test_lower_quality_proper_does_not_replace_final_quality(self):
        import os
        import tempfile

        show, episode = self._prepare(9515, DOWNLOADED)
        incoming_name = self.proper.replace("1080p", "720p")
        with tempfile.TemporaryDirectory() as folder:
            show_dir = os.path.join(folder, show.name)
            incoming_dir = os.path.join(folder, show.name + " incoming")
            os.makedirs(show_dir)
            os.makedirs(incoming_dir)
            show.location = show_dir
            show.save_to_db()
            existing = os.path.join(show_dir, self.prior + ".mkv")
            incoming = os.path.join(incoming_dir, incoming_name + ".mkv")
            with open(existing, "wb") as handle:
                handle.write(b"final-1080p-bytes")
            with open(incoming, "wb") as handle:
                handle.write(b"proper-720p")
            episode.location = existing
            episode.save_to_db()

            def load_episode(episode_object, season, episode_number, allow_indexer=True, db_row=None):
                episode_object.load_from_db(season, episode_number, row=db_row)

            with patch("sickchill.tv.TVEpisode.specify_episode", load_episode):
                show.flush_episodes()
                processor = PostProcessor(incoming, release_name=incoming_name, process_method="move")
                processed = processor.process()
            self.assertFalse(processed)
            self.assertIn("final", (processor.failure_reason or "").lower())
            self.assertTrue(os.path.isfile(existing))
            self.assertTrue(os.path.isfile(incoming))
            with open(existing, "rb") as handle:
                self.assertEqual(handle.read(), b"final-1080p-bytes")


class ProperNamingVariantTests(unittest.TestCase):
    def test_correction_tags_in_common_release_positions(self):
        from sickchill.helper import helpers

        accepted = [
            "Show.S01E01.1080p.HDTV.x264.PROPER-GROUP",
            "Show.S01E01.PROPER.MULTi.1080p.WEB-DL-GROUP",
            "Show.S01E01.proper.1080p.HDTV.x264-GROUP",
            "Show.S01E01.Proper.1080p.HDTV.x264-GROUP",
            "Web.Therapy.S01E01.PROPER.1080p.HDTV.x264-GROUP",
            "THE.REAL.S01E01.REAL.1080p.HDTV.x264-GROUP",
            "[Group] Show - 01 [1080p][PROPER]",
        ]
        for name in accepted:
            self.assertTrue(helpers.release_name_has_proper_token(name), name)

        self.assertFalse(helpers.release_name_has_proper_token("Show.S01E01.THE.REAL.HDTV"))
        self.assertFalse(helpers.release_name_has_proper_token("The.Real.Housewives.S01E01.1080p.HDTV.x264-GROUP"))
        folder = r"C:\tmp\Show.S01E01.PROPER.1080p.HDTV.x264-GROUP\show.s01e01.1080p.hdtv.x264-group.mkv"
        self.assertTrue(helpers.release_name_has_proper_token(folder))
        self.assertTrue(helpers.release_name_has_proper_token("Show S01E01 PROPER 1080p HDTV x264-GROUP"))
        self.assertTrue(helpers.release_name_has_proper_token("Show.S01E01.PROPER.1080p.HDTV.x264-GROUP"))
        spaced_folder = r"C:\tmp\Show S01E01 PROPER 1080p HDTV x264-GROUP\show s01e01.mkv"
        self.assertTrue(helpers.release_name_has_proper_token(spaced_folder))
        self.assertEqual(helpers.proper_correction_tokens(spaced_folder), ["PROPER"])
        windows_path = r"C:\tmp\Show.S01E01.PROPER.1080p.HDTV.x264-GROUP\show.s01e01.1080p.hdtv.x264-group.mkv"
        self.assertTrue(helpers.release_name_has_proper_token(windows_path))
        raw_tokens = [match.group(0) for match in helpers.re.finditer(r"[^.\s\\_\-\[\]]+", windows_path)]
        self.assertTrue(raw_tokens)
        self.assertTrue(all("\\" not in token for token in raw_tokens))
        self.assertIn("PROPER", [token for _start, _end, token in helpers._proper_correction_spans(windows_path)])

    def test_title_real_is_kept_when_matching_a_correction(self):
        from sickchill.helper import helpers

        prior = "THE.REAL.S01E01.1080p.HDTV.x264-GROUP"
        self.assertTrue(helpers.proper_matches_prior_release("THE.REAL.S01E01.REAL.1080p.HDTV.x264-GROUP", prior))
        self.assertEqual(
            helpers.normalized_release_tokens("THE.REAL.S01E01.REAL.1080p.HDTV.x264-GROUP", drop_proper=True),
            helpers.normalized_release_tokens(prior, drop_proper=True),
        )

    def test_bracketed_proper_is_dropped_from_the_comparison(self):
        from sickchill.helper import helpers

        self.assertTrue(helpers.proper_matches_prior_release("Show.S01E01.[PROPER].1080p.HDTV.x264-GROUP", "Show.S01E01.1080p.HDTV.x264-GROUP"))
        self.assertTrue(helpers.proper_matches_prior_release("[Group] Show - 01 [1080p][PROPER]", "[Group] Show - 01 [1080p]"))
        self.assertTrue(helpers.proper_matches_prior_release("Show.S01E01.PROPER.1080p.HDTV.x264-GROUP", "Show.S01E01.1080p.HDTV.x264-GROUP"))
        self.assertIn("real", helpers.normalized_release_tokens("THE.REAL.S01E01.REAL.1080p.HDTV.x264-GROUP", drop_proper=True))

    def test_allowed_only_snatch_is_not_snatched_best(self):
        show = SimpleNamespace(quality=Quality.combineQualities([Quality.HDTV, Quality.FULLHDTV], []), is_anime=False)
        result = SimpleNamespace(name="Show.S01E01.720p.HDTV", quality=Quality.HDTV, episodes=[SimpleNamespace(show=show)])
        self.assertFalse(is_first_best_match(result))
        self.assertTrue(is_final_result(result))

    def test_preferred_result_beats_higher_allowed_result(self):
        from sickchill.search.search import _merge_ranked_candidates

        show = SimpleNamespace(quality=Quality.combineQualities([Quality.FULLHDBLURAY], [Quality.HDWEBDL]))
        allowed = SimpleNamespace(quality=Quality.FULLHDBLURAY, url="http://allowed", name="allowed", show=show)
        preferred = SimpleNamespace(quality=Quality.HDWEBDL, url="http://preferred", name="preferred", show=show)
        merged = _merge_ranked_candidates([allowed], [preferred])
        self.assertEqual(merged[0].url, "http://preferred")

    def test_allowed_season_pack_is_not_final_when_preferred_exists(self):
        show = SimpleNamespace(quality=Quality.combineQualities([Quality.HDTV], [Quality.FULLHDTV]), is_anime=False)
        pack = SimpleNamespace(name="Show.S01.720p.HDTV", quality=Quality.HDTV, episodes=[SimpleNamespace(show=show)])
        self.assertFalse(is_final_result(pack))


class LowerPreferredDailySearchTests(conftest.SickChillTestDBCase):
    def setUp(self):
        super().setUp()
        self.require_words = settings.REQUIRE_WORDS
        settings.REQUIRE_WORDS = ""

    def tearDown(self):
        settings.REQUIRE_WORDS = self.require_words
        super().tearDown()

    def test_daily_cache_keeps_a_lower_preferred_quality(self):
        from sickchill import db
        from sickchill.providers.GenericProvider import GenericProvider
        from sickchill.search.tvcache import TVCache

        show = _show(9821, [Quality.FULLHDTV, Quality.FULLHDWEBDL], [Quality.HDTV])
        _episode(show, DOWNLOADED, Quality.FULLHDTV)
        settings.show_list = [show]
        wanted = wanted_episodes(show, sc_today() - datetime.timedelta(days=3))
        self.assertEqual(len(wanted), 1)
        self.assertIn(Quality.HDTV, wanted[0].wantedQuality)

        cache = TVCache(GenericProvider("LowerPreferred"))
        cache_db = db.DBConnection("cache.db")
        cache_db.action("DELETE FROM results")
        cache_db.action(
            "INSERT INTO results (provider, name, season, episodes, indexerid, url, time, quality, release_group, version, seeders, leechers, size) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                cache.provider_id,
                f"{show.name}.S01E01.720p.HDTV.x264-GROUP",
                1,
                "|1|",
                show.indexerid,
                "http://example/720",
                1,
                Quality.HDTV,
                "GROUP",
                1,
                1,
                1,
                1,
            ],
        )
        found = cache.find_needed_episodes(wanted, manual_search=False)
        qualities = [item.quality for results in found.values() for item in results]
        self.assertEqual(qualities, [Quality.HDTV])

    def test_current_preferred_is_not_wanted(self):
        show = _show(9822, [Quality.FULLHDTV], [Quality.HDTV])
        _episode(show, DOWNLOADED, Quality.HDTV)
        self.assertEqual(wanted_episodes(show, sc_today() - datetime.timedelta(days=3)), [])


class AnimeFinalResultTests(conftest.SickChillTestDBCase):
    def _result(self, show, group):
        show.anime = 1
        from sickchill.show.blackandwhitelist import BlackAndWhiteList

        show.release_groups = BlackAndWhiteList(show.indexerid)
        return SimpleNamespace(name=f"[{group}] {show.name} - 01", quality=Quality.HDTV, show=show, episodes=[], release_group=group)

    def test_anime_group_lists_control_final_results(self):
        show = _show(9831, [Quality.HDTV])
        self.assertTrue(is_final_result(self._result(show, "GoodGroup")))

        show.release_groups.set_white_keywords(["GoodGroup"])
        self.assertTrue(is_final_result(self._result(show, "GoodGroup")))
        self.assertFalse(is_final_result(self._result(show, "OtherGroup")))

        show.release_groups.set_white_keywords([])
        show.release_groups.set_black_keywords(["BadGroup"])
        self.assertFalse(is_final_result(self._result(show, "BadGroup")))
        self.assertTrue(is_final_result(self._result(show, "GoodGroup")))
