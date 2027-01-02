import time
import traceback
from typing import TYPE_CHECKING

from sickchill import logger, settings
from sickchill.show.History import History

if TYPE_CHECKING:
    from sickchill.databases.movie import Movie

from sickchill import common
from sickchill.helper import generic_queue, ui
from sickchill.search import search

BACKLOG_SEARCH = 10
DAILY_SEARCH = 20
FAILED_SEARCH = 30
MANUAL_SEARCH = 40
EPISODE_SUBTITLE_SEARCH = 50
PROPER_SEARCH = 15  # between backlog and daily; low priority proper upgrades

MANUAL_SEARCH_HISTORY = []
MANUAL_SEARCH_HISTORY_SIZE = 100


class SearchQueue(generic_queue.GenericQueue):
    def __init__(self):
        super().__init__()
        self.queue_name = "SEARCHQUEUE"
        self.watch_stuck_items = True

    def is_in_queue(self, show, segment):
        for cur_item in self.queue:
            if isinstance(cur_item, BacklogQueueItem) and cur_item.show == show and cur_item.segment == segment:
                return True
        return False

    def is_ep_in_queue(self, segment):
        for cur_item in self.queue:
            if isinstance(cur_item, (ManualSearchQueueItem, FailedQueueItem)) and cur_item.segment == segment:
                return True
        return False

    def find_ep_subtitle_item(self, segment, force_lang=None):
        """
        Find a subtitle queue/current item for this episode and language.

        force_lang is part of identity so a retry for a different language is not
        treated as a duplicate of an existing job. Empty strings normalize to None.
        """
        force_lang = SubtitleEpisodeQueueItem.normalize_force_lang(force_lang)
        for cur_item in self.queue + ([self.currentItem] if self.currentItem else []):
            if not isinstance(cur_item, SubtitleEpisodeQueueItem):
                continue
            if cur_item.segment != segment:
                continue
            if cur_item.force_lang == force_lang:
                return cur_item
        return None

    def is_ep_subtitle_in_queue(self, segment, force_lang=None):
        return self.find_ep_subtitle_item(segment, force_lang=force_lang) is not None

    def queue_head_kind(self):
        """Return a short name for whatever is currently running, or None."""
        current = self.currentItem
        if current is None:
            return None
        if isinstance(current, DailySearchQueueItem):
            return "daily"
        if isinstance(current, ProperSearchQueueItem):
            return "proper"
        if isinstance(current, (BacklogQueueItem, MovieQueueItem)):
            return "backlog"
        if isinstance(current, FailedQueueItem):
            return "failed"
        if isinstance(current, ManualSearchQueueItem):
            return "manual"
        if isinstance(current, SubtitleEpisodeQueueItem):
            return "subtitle"
        return "other"

    def is_proper_search_in_progress(self):
        for cur_item in self.queue + [self.currentItem]:
            if isinstance(cur_item, ProperSearchQueueItem):
                return True
        return False

    def is_show_in_queue(self, show):
        for cur_item in self.queue:
            if isinstance(cur_item, (ManualSearchQueueItem, FailedQueueItem)) and cur_item.show.indexerid == show:
                return True
        return False

    def is_movie_in_queue(self, movie: "Movie"):
        for cur_item in self.queue:
            if isinstance(cur_item, MovieQueueItem) and cur_item.movie.pk == movie.pk:
                return True
        return False

    def get_all_ep_from_queue(self, show):
        ep_obj_list = []
        for cur_item in self.queue:
            if isinstance(cur_item, (ManualSearchQueueItem, FailedQueueItem)) and str(cur_item.show.indexerid) == show:
                ep_obj_list.append(cur_item)
        return ep_obj_list

    def pause_backlog(self):
        self.min_priority = generic_queue.QueuePriorities.HIGH

    def unpause_backlog(self):
        self.min_priority = 0

    def is_backlog_paused(self):
        # backlog priorities are NORMAL, this should be done properly somewhere
        return self.min_priority >= generic_queue.QueuePriorities.NORMAL

    def is_manualsearch_in_progress(self):
        # Only referenced in webserve.py, only current running manualsearch or failedsearch is needed!!
        return bool(isinstance(self.currentItem, (ManualSearchQueueItem, FailedQueueItem)))

    def is_backlog_in_progress(self):
        for cur_item in self.queue + [self.currentItem]:
            if isinstance(cur_item, (BacklogQueueItem, MovieQueueItem)):
                return True
        return False

    def is_dailysearch_in_progress(self):
        for cur_item in self.queue + [self.currentItem]:
            if isinstance(cur_item, DailySearchQueueItem):
                return True
        return False

    def queue_length(self):
        length = {"backlog": 0, "daily": 0, "manual": 0, "failed": 0, "subtitle": 0, "proper": 0, "connectivity": 0}
        for cur_item in self.queue + [self.currentItem]:
            if isinstance(cur_item, DailySearchQueueItem):
                length["daily"] += 1
            elif isinstance(cur_item, ProperSearchQueueItem):
                length["proper"] += 1
            elif isinstance(cur_item, (BacklogQueueItem, MovieQueueItem)):
                length["backlog"] += 1
            elif isinstance(cur_item, ManualSearchQueueItem):
                length["manual"] += 1
            elif isinstance(cur_item, FailedQueueItem):
                length["failed"] += 1
            elif isinstance(cur_item, SubtitleEpisodeQueueItem):
                length["subtitle"] += 1
            elif self._is_connectivity_item(cur_item):
                length["connectivity"] += 1
        return length

    def stuck_threshold(self, item):
        if isinstance(item, (ManualSearchQueueItem, FailedQueueItem, SubtitleEpisodeQueueItem)):
            return int(getattr(settings, "CONNECTIVITY_STUCK_MANUAL", 600) or 600)
        if isinstance(item, DailySearchQueueItem):
            return int(getattr(settings, "CONNECTIVITY_STUCK_DAILY", 1800) or 1800)
        if isinstance(item, (BacklogQueueItem, MovieQueueItem)):
            return int(getattr(settings, "CONNECTIVITY_STUCK_BACKLOG", 3600) or 3600)
        return super().stuck_threshold(item)

    def add_item(self, item, front=False):
        should_add = False
        if self._is_connectivity_item(item):
            should_add = not self._queued_connectivity_check()
        elif isinstance(item, DailySearchQueueItem):
            # daily searches
            should_add = True
        elif isinstance(item, ProperSearchQueueItem):
            should_add = not self.is_proper_search_in_progress()
        elif isinstance(item, BacklogQueueItem):
            # backlog searches
            should_add = not self.is_in_queue(item.show, item.segment)
        elif isinstance(item, (ManualSearchQueueItem, FailedQueueItem)):
            # manual and failed searches
            should_add = not self.is_ep_in_queue(item.segment)
        elif isinstance(item, SubtitleEpisodeQueueItem):
            existing = self.find_ep_subtitle_item(item.segment, force_lang=item.force_lang)
            if existing is not None:
                # Already running: return active item unchanged.
                if existing is self.currentItem:
                    return existing
                # Queued: only promote when front was requested; otherwise leave priority/position alone.
                if front:
                    return self.promote_item(existing) or existing
                return existing
            should_add = True
        elif isinstance(item, MovieQueueItem):
            should_add = not self.is_movie_in_queue(item.movie)
        else:
            logger.debug("Not adding item, it's already in the queue")

        if should_add:
            return super().add_item(item, front=front)
        return None


class DailySearchQueueItem(generic_queue.QueueItem):
    def __init__(self):
        super().__init__("Daily Search", DAILY_SEARCH)
        self.success = None

    def run(self):
        super().run()

        try:
            logger.info("Beginning daily search for new episodes")
            found_results = search.search_for_needed_episodes()

            if not found_results:
                logger.info("No needed episodes found")
            else:
                covered_episodes = set()
                seen_urls = set()
                for result in found_results:
                    if result.url and result.url in seen_urls:
                        continue
                    if result.episodes and all(episode in covered_episodes for episode in result.episodes):
                        continue
                    if result.url:
                        seen_urls.add(result.url)
                    logger.info(f"Downloading {result.name} from {result.provider.name}")
                    if search.snatch_episode(result):
                        covered_episodes.update(result.episodes)
                        self.success = True

                    # give the CPU a break
                    time.sleep(common.cpu_presets[settings.CPU_PRESET])
        except Exception as error:
            logger.error(f"Daily search failed: {error}")
            logger.debug(traceback.format_exc())

        if self.success is None:
            self.success = False

        super().finish()
        self.finish()


class ProperSearchQueueItem(generic_queue.QueueItem):
    """Low-priority proper/repack/real upgrade search (Phase 3)."""

    def __init__(self, force=False):
        super().__init__("Proper Search", PROPER_SEARCH)
        self.priority = generic_queue.QueuePriorities.LOW
        self.force = force
        self.success = None

    def run(self):
        super().run()
        try:
            finder = settings.properFinderScheduler.action
            finder.run_search(force=self.force)
            self.success = True
        except Exception as error:
            logger.error(f"Proper search failed: {error}")
            logger.debug(traceback.format_exc())
            self.success = False
        super().finish()
        self.finish()


class ManualSearchQueueItem(generic_queue.QueueItem):
    def __init__(self, show, segment, downCurQuality=False):
        super().__init__("Manual Search", MANUAL_SEARCH)
        self.priority = generic_queue.QueuePriorities.HIGH
        self.name = f"MANUAL-{show.indexerid}"
        self.success = None
        self.show = show
        self.segment = segment
        self.started = None
        self.downCurQuality = downCurQuality

    def run(self):
        super().run()

        try:
            logger.info(f"Beginning manual search for: [{self.segment.pretty_name}]")
            self.started = True

            search_result = search.search_providers(self.show, [self.segment], True, self.downCurQuality)

            if search_result:
                candidates = [search_result[0]] + [item for item in getattr(search_result[0], "alternatives", []) or [] if item is not search_result[0]]
                seen_urls = set()
                for result in candidates:
                    if result.url and result.url in seen_urls:
                        continue
                    if result.url:
                        seen_urls.add(result.url)
                    logger.info(f"Downloading {result.name} from {result.provider.name}")
                    self.success = search.snatch_episode(result)

                    # give the CPU a break
                    time.sleep(common.cpu_presets[settings.CPU_PRESET])
                    if self.success:
                        break

            else:
                ui.notifications.message("No downloads were found", "Couldn't find a download for <i>{0}</i>".format(self.segment.pretty_name))

                logger.info(f"Unable to find a download for: [{self.segment.pretty_name}]")

        except Exception as error:
            logger.error(f"Manual search failed for [{self.show.name}]: {error}")
            logger.debug(traceback.format_exc())

        # ## Keep a list with the 100 last executed searches
        fifo(MANUAL_SEARCH_HISTORY, self, MANUAL_SEARCH_HISTORY_SIZE)

        if self.success is None:
            self.success = False

        super().finish()
        self.finish()


def _live_status(episode):
    """Current episode status. The database wins when a later request already saved it."""
    memory = getattr(episode, "status", None)
    memory = memory if isinstance(memory, int) else None
    show = getattr(episode, "show", None)
    season = getattr(episode, "season", None)
    number = getattr(episode, "episode", None)
    indexer_id = getattr(show, "indexerid", None)
    if indexer_id is None or season is None or number is None:
        return memory
    try:
        from sickchill import db

        rows = db.DBConnection().select(
            "SELECT status FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?",
            [indexer_id, int(season), int(number)],
        )
    except Exception:
        return memory
    if not rows:
        return memory
    try:
        return int(rows[0]["status"])
    except (TypeError, ValueError, KeyError, IndexError):
        return memory


def _backlog_blocked():
    return tuple(common.Quality.ARCHIVED) + (common.UNAIRED, common.SKIPPED, common.IGNORED)


def _failed_blocked():
    return (common.UNAIRED, common.SKIPPED, common.IGNORED)


def _still_allowed(episode, blocked) -> bool:
    status = _live_status(episode)
    if status is None:
        return True
    return status not in blocked


def _result_still_allowed(result, blocked) -> bool:
    return all(_still_allowed(episode, blocked) for episode in (getattr(result, "episodes", None) or []))


def _episode_key(episode):
    return (getattr(episode, "season", None), getattr(episode, "episode", None))


def _episodes_for_candidate(search_results, candidate):
    """Every episode attached to this candidate URL across the backlog results."""
    url = getattr(candidate, "url", None)
    episodes = []
    sources = []
    for result in search_results or []:
        sources.append(result)
        sources.extend(item for item in getattr(result, "alternatives", None) or [] if item is not result)
    for item in sources:
        if item is not candidate and (not url or getattr(item, "url", None) != url):
            continue
        for episode in getattr(item, "episodes", None) or []:
            if episode not in episodes:
                episodes.append(episode)
    return episodes or list(getattr(candidate, "episodes", None) or [])


class BacklogQueueItem(generic_queue.QueueItem):
    def __init__(self, show, segment):
        super().__init__("Backlog", BACKLOG_SEARCH)
        self.priority = generic_queue.QueuePriorities.LOW
        self.name = f"BACKLOG-{show.indexerid}"
        self.success = None
        self.show = show
        self.segment = segment

    def run(self):
        super().run()

        blocked = _backlog_blocked()
        self.segment = [episode for episode in self.segment if _still_allowed(episode, blocked)]
        if not self.show.paused and self.segment:
            try:
                logger.info(f"Beginning backlog search for: [{self.show.name}]")
                searchResult = search.search_providers(self.show, self.segment, False)

                if searchResult:
                    covered = set()
                    submitted_urls = set()
                    for result in searchResult:
                        candidates = [result] + [item for item in getattr(result, "alternatives", []) or [] if item is not result]
                        for candidate in candidates:
                            url = getattr(candidate, "url", None)
                            if url and url in submitted_urls:
                                continue
                            episodes = _episodes_for_candidate(searchResult, candidate)
                            uncovered = [episode for episode in episodes if _episode_key(episode) not in covered]
                            if not uncovered:
                                continue
                            candidate.episodes = episodes
                            if not _result_still_allowed(candidate, blocked):
                                logger.info(f"Skipping {candidate.name}: episode status changed before the snatch")
                                continue
                            if url:
                                submitted_urls.add(url)
                            logger.info(f"Downloading {candidate.name} from {candidate.provider.name}")
                            if search.snatch_episode(candidate):
                                covered.update(_episode_key(episode) for episode in episodes)
                                if all(_episode_key(episode) in covered for episode in self.segment):
                                    break
                                continue

                            # give the CPU a break
                            time.sleep(common.cpu_presets[settings.CPU_PRESET])
                        if all(_episode_key(episode) in covered for episode in self.segment):
                            break
                else:
                    logger.info(f"No needed episodes found during backlog search for: [{self.show.name}]")
            except Exception as error:
                logger.error(f"Backlog search failed for [{self.show.name}]: {error}")
                logger.debug(traceback.format_exc())

        super().finish()
        self.finish()


class MovieQueueItem(generic_queue.QueueItem):
    def __init__(self, movie: "Movie"):
        super().__init__("Movie", BACKLOG_SEARCH)
        self.priority = generic_queue.QueuePriorities.LOW
        self.name = f"BACKLOG-{movie.tmdb_id}"
        self.success = None
        self.movie = movie

    def run(self):
        super().run()

        if not self.movie.paused:
            try:
                logger.info(f"Beginning backlog search for: [{self.movie.name}]")
                settings.movie_list.search_providers(self.movie)
                if not self.movie.results:
                    logger.info(_("No needed movie results found during backlog search for: [{name}]".format(name=self.movie.name)))
                else:
                    for result in self.movie.results:
                        # just use the first result for now
                        logger.info(f"Downloading {result.name} from {result.provider}")
                        settings.movie_list.snatch_movie(result)

                        # give the CPU a break
                        time.sleep(common.cpu_presets[settings.CPU_PRESET])
            except Exception as error:
                logger.error(f"Backlog search failed for [{self.movie.name}]: {error}")
                logger.debug(traceback.format_exc())

        super().finish()
        self.finish()


class FailedQueueItem(generic_queue.QueueItem):
    def __init__(self, show, segment, downCurQuality=False):
        super().__init__("Retry", FAILED_SEARCH)
        self.priority = generic_queue.QueuePriorities.HIGH
        self.name = f"RETRY-{show.indexerid}"
        self.show = show
        self.segment = segment
        self.success = None
        self.started = None
        self.downCurQuality = downCurQuality

    def run(self):
        super().run()
        self.started = True

        blocked = _failed_blocked()
        self.segment = [episode for episode in self.segment if _still_allowed(episode, blocked)]
        try:
            for epObj in self.segment:
                History().mark_failed(epObj)
                logger.info(f"Beginning failed download search for: [{epObj.pretty_name}]")

            # If it is wanted, self.downCurQuality doesn't matter
            # if it isn't wanted, we need to make sure to not overwrite the existing ep that we reverted to!
            search_result = search.search_providers(self.show, self.segment, True) if self.segment else None

            if search_result:
                for result in search_result:
                    if not _result_still_allowed(result, blocked):
                        logger.info(f"Skipping {result.name}: episode status changed before the snatch")
                        continue
                    # Same per-result fallback as a manual search. Stop this result after one success.
                    candidates = [result] + [item for item in getattr(result, "alternatives", []) or [] if item is not result]
                    seen_urls = set()
                    for candidate in candidates:
                        if candidate.url and candidate.url in seen_urls:
                            continue
                        if candidate.url:
                            seen_urls.add(candidate.url)
                        logger.info(f"Downloading {candidate.name} from {candidate.provider.name}")
                        snatched = search.snatch_episode(candidate)

                        # give the CPU a break
                        time.sleep(common.cpu_presets[settings.CPU_PRESET])
                        if snatched:
                            break
            else:
                pass
                # logger.info(f"No valid episode found to retry for: [{self.segment.pretty_name}]")
        except Exception as error:
            logger.error(f"Retry search failed for [{self.show.name}]: {error}")
            logger.debug(traceback.format_exc())

        # ## Keep a list with the 100 last executed searches
        fifo(MANUAL_SEARCH_HISTORY, self, MANUAL_SEARCH_HISTORY_SIZE)

        if self.success is None:
            self.success = False

        super().finish()
        self.finish()


class SubtitleEpisodeQueueItem(generic_queue.QueueItem):
    """Download subtitles for a single episode (SEARCHQUEUE, does not block SHOWQUEUE)."""

    @staticmethod
    def normalize_force_lang(force_lang):
        """Treat None and blank strings as the same unforced subtitle search."""
        if force_lang is None:
            return None
        if isinstance(force_lang, str):
            force_lang = force_lang.strip()
            return force_lang or None
        return force_lang

    def __init__(self, show, segment, force_lang=None):
        super().__init__("Episode Subtitle", EPISODE_SUBTITLE_SEARCH)
        self.priority = generic_queue.QueuePriorities.HIGH
        self.name = f"SUBTITLE-{show.indexerid}-{segment.season}x{segment.episode}"
        self.show = show
        self.segment = segment
        self.force_lang = self.normalize_force_lang(force_lang)
        self.success = None
        self.started = None

    def run(self):
        super().run()
        self.started = True
        try:
            logger.info(f"Beginning subtitle search for: [{self.segment.pretty_name}]")
            if self.force_lang:
                new_subtitles = self.segment.download_subtitles(force_lang=self.force_lang)
            else:
                new_subtitles = self.segment.download_subtitles()

            if new_subtitles:
                from sickchill.show import subtitles as subtitle_module

                new_languages = [subtitle_module.name_from_code(code) for code in new_subtitles]
                status = _("New subtitles downloaded: {new_subtitle_languages}").format(new_subtitle_languages=", ".join(new_languages))
                self.success = True
            else:
                status = _("No subtitles downloaded")
                self.success = False

            ui.notifications.message(self.show.name, status)
        except Exception as error:
            self.success = False
            logger.warning(f"Subtitle search failed for [{self.segment.pretty_name}]: {error}")
            logger.debug(traceback.format_exc())
            ui.notifications.error(self.show.name, _("Subtitle download failed"))

        if self.success is None:
            self.success = False

        super().finish()
        self.finish()


def fifo(my_list, item, max_size=100):
    if len(my_list) >= max_size:
        my_list.pop(0)
    my_list.append(item)
