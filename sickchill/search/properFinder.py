import datetime
import operator
import threading
import time
import traceback

from guessit import guessit

from sickchill import db, logger, settings
from sickchill.common import DOWNLOADED, SNATCHED, SNATCHED_BEST, SNATCHED_PROPER, Quality, cpu_presets
from sickchill.helper import helpers
from sickchill.helper.exceptions import AuthException
from sickchill.helper.network_timezones import sc_now
from sickchill.helper.scdatetime import format_preset_datetime, sctimeago
from sickchill.process.name_parser.parser import InvalidNameException, InvalidShowException, NameParser
from sickchill.providers import sorted_provider_list
from sickchill.search.search import pick_best_result, snatch_episode
from sickchill.show.History import History


class ProperFinder(object):
    def __init__(self):
        self.amActive = False

    def run(self, force=False):
        """
        Schedule a proper search on the SearchQueue (low priority) so it does not
        race daily/backlog provider traffic on the FINDPROPERS thread.

        :param force: Enqueue even if backlog is running
        """
        from sickchill.search.search_queue import ProperSearchQueueItem

        search_queue = settings.searchQueueScheduler.action
        if search_queue.is_proper_search_in_progress():
            logger.info(_("Proper search already queued or running, skipping"))
            return

        if not force and search_queue.is_backlog_in_progress():
            logger.info(_("Backlog in progress, deferring proper search until next cycle"))
            return

        search_queue.add_item(ProperSearchQueueItem(force=force))
        logger.info(_("Queued proper search on SEARCHQUEUE"))

    def run_search(self, force=False):
        """
        Perform the proper search (called from ProperSearchQueueItem).

        :param force: Currently unused; reserved for forced runs
        """
        if self.amActive:
            logger.debug(_("Proper search already active, skipping"))
            return

        logger.info(_("Beginning the search for new propers"))
        self.amActive = True
        try:
            self._provider_scan_complete = False
            propers = self._get_propers()

            if propers:
                self._download_propers(propers)

            # A failed provider must not move the window past releases it never returned.
            if self._provider_scan_complete:
                self._set_last_proper_search(sc_now().toordinal())
            else:
                logger.info(_("Proper search left the window unchanged because a provider failed"))

            when = sctimeago(settings.properFinderScheduler.timeLeft())
            logger.info(_("Completed the search for new propers, next check approximately {when}").format(when=when))
        finally:
            self.amActive = False

    # Overlap when using last_proper_search so we do not miss edge releases
    _PROPER_OVERLAP = datetime.timedelta(hours=6)

    def _proper_search_date(self):
        """Incremental watermark: max(last_proper_search - overlap, now - max_window)."""
        now = sc_now()
        max_days = int(getattr(settings, "DOWNLOAD_PROPERS_WINDOW_DAYS", 2) or 2)
        max_days = min(7, max(1, max_days))
        floor = now - datetime.timedelta(days=max_days)
        last = self._get_last_proper_search()
        if last <= datetime.date.min:
            return floor
        last_dt = datetime.datetime.combine(last, datetime.time(), tzinfo=now.tzinfo)
        return max(last_dt - self._PROPER_OVERLAP, floor)

    def process_cached_propers(self, providers):
        """Snatch RSS-cache PROPER/REPACK/REAL that already match history (daily path)."""
        if not providers or not getattr(settings, "DOWNLOAD_PROPERS", False):
            return
        if self.amActive:
            logger.debug(_("Proper search already active, skipping daily cached propers"))
            return

        propers = self._get_propers(providers=providers, cache_only=True)
        if propers:
            self._download_propers(propers)

    def _get_propers(self, providers=None, cache_only=False):
        """
        Walk providers for propers
        """
        propers = {}
        scan_complete = True

        search_date = self._proper_search_date()
        logger.debug(_("Proper search window starts at {when}").format(when=format_preset_datetime(search_date)))

        # for each provider get a list of the proper releases
        original_thread_name = threading.current_thread().name
        if providers is None:
            providers = [x for x in sorted_provider_list(settings.RANDOMIZE_PROVIDERS) if x.is_active]
        for provider in providers:
            threading.current_thread().name = f"{original_thread_name} :: [{provider.name}]"

            if cache_only:
                logger.debug(_("Checking cached PROPER releases from {name}").format(name=provider.name))
            else:
                logger.info(_("Searching for any new PROPER releases from {name}").format(name=provider.name))

            try:
                if cache_only:
                    if getattr(provider, "cache", None) is None:
                        continue
                    from sickchill.providers.GenericProvider import GenericProvider

                    # Base find_propers is cache.list_propers; skip TorrentProvider live search.
                    provider_propers = GenericProvider.find_propers(provider, search_date)
                else:
                    # Refresh RSS/cache under min_time so NZB/torrent list_propers sees recent titles
                    # without forcing an extra hit when daily search already updated the cache.
                    if getattr(provider, "cache", None) is not None:
                        try:
                            provider.cache.update_cache()
                        except Exception as error:
                            logger.debug(_("Cache update before propers failed for {name}: {error}").format(name=provider.name, error=error))

                    provider_propers = provider.find_propers(search_date)
            except AuthException as error:
                logger.warning(_("Authentication error: {error}").format(error=error))
                scan_complete = False
                continue
            except Exception as error:
                logger.exception(_("Exception while searching propers in {name}, skipping: {error}").format(name=provider.name, error=error))
                logger.debug(traceback.format_exc())
                scan_complete = False
                continue

            # Keep every provider URL for this name until one passes selection.
            for proper in provider_propers:
                if not helpers.release_name_has_proper_token(proper.name):
                    logger.debug(_("find_propers returned a non-proper, we have caught and skipped it."))
                    continue

                name = self._generic_name(proper.name)
                proper.provider = provider
                propers.setdefault(name, []).append(proper)
                if len(propers[name]) == 1:
                    logger.debug(_("Found new proper: {name}").format(name=proper.name))

            threading.current_thread().name = original_thread_name

        # Newest copy of each name first, with the other provider URLs still attached.
        representatives = []
        for group in propers.values():
            group.sort(key=operator.attrgetter("date"), reverse=True)
            primary = group[0]
            primary.url_choices = group
            representatives.append(primary)
        sorted_propers = sorted(representatives, key=operator.attrgetter("date"), reverse=True)
        self._provider_scan_complete = scan_complete
        final_propers = []
        pack_episode_keys = set()
        selected_keys = set()

        for proper in sorted_propers:
            try:
                parse_result = NameParser(False).parse(proper.name)
            except (InvalidNameException, InvalidShowException) as error:
                logger.debug(_("Error parsing {name}: {error}").format(name=proper.name, error=error))
                continue

            if not parse_result.series_name:
                continue

            if parse_result.show.paused:
                logger.debug(_("Ignoring {name} because {show} is paused").format(name=proper.name, show=proper.show.name))
                continue

            is_season_pack = not parse_result.episode_numbers
            if is_season_pack and parse_result.season_number is None:
                logger.debug(_("Ignoring {name} because it's for a full season rather than specific episode").format(name=proper.name))
                continue

            logger.debug(_("Result {name} matched to {show_name}").format(name=parse_result.original_name, show_name=parse_result.show.name))

            # set the indexerid in the db to the show's indexerid
            proper.indexerid = parse_result.show.indexerid

            # set the indexer in the db to the show's indexer
            proper.indexer = parse_result.show.indexer

            # populate our Proper instance
            proper.show = parse_result.show
            proper.season = parse_result.season_number if parse_result.season_number is not None else 1
            proper.episode = parse_result.episode_numbers[0] if parse_result.episode_numbers else -1
            proper.release_group = parse_result.release_group
            proper.version = parse_result.version
            try:
                guess = guessit(proper.name, {"type": "episode"})
            except Exception:
                guess = None
            guess_quality = Quality.quality_from_guess(guess, parse_result.is_anime) if guess else Quality.UNKNOWN
            proper.quality = guess_quality if guess_quality != Quality.UNKNOWN else parse_result.quality
            if proper.quality in (None, Quality.UNKNOWN):
                proper.quality = Quality.nameQuality(proper.name, parse_result.is_anime, guess=guess or {})
            proper.content = None

            # A dead first URL must not hide another provider's copy of this proper.
            best_result = None
            for choice in getattr(proper, "url_choices", None) or [proper]:
                proper.url = choice.url
                proper.provider = choice.provider
                best_result = pick_best_result(proper, parse_result.show)
                if best_result:
                    break
            if not best_result:
                logger.debug(_("Proper {name} was rejected by release filters").format(name=proper.name))
                continue

            # only get anime proper if it has release group and version
            if best_result.show.is_anime and not best_result.release_group and best_result.version == -1:
                logger.debug(_("Proper {name} doesn't have a release group and version, ignoring it").format(name=best_result.name))
                continue

            main_db_con = db.DBConnection()
            if is_season_pack:
                sql_results = main_db_con.select(
                    # Rows without an episode number are invalid; the startup sanity check reports them.
                    "SELECT episode, status FROM tv_episodes WHERE showid = ? AND season = ? AND episode IS NOT NULL",
                    [best_result.indexerid, best_result.season],
                )
                status_episodes = set()
                for row in sql_results or []:
                    old_status, old_quality = Quality.splitCompositeStatus(int(row["status"]))
                    if old_status in (DOWNLOADED, SNATCHED, SNATCHED_BEST, SNATCHED_PROPER) and old_quality == best_result.quality:
                        status_episodes.add(int(row["episode"]))
                if len(status_episodes) < 2:
                    continue
            else:
                sql_results = main_db_con.select(
                    "SELECT status FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?",
                    [best_result.indexerid, best_result.season, best_result.episode],
                )
                if not sql_results:
                    continue

                # only keep the proper if we have already retrieved the same quality ep (don't get better/worse ones)
                old_status, old_quality = Quality.splitCompositeStatus(int(sql_results[0]["status"]))
                if old_status not in (DOWNLOADED, SNATCHED, SNATCHED_BEST, SNATCHED_PROPER) or old_quality != best_result.quality:
                    continue

            # check if we actually want this proper (if it's the right release group and a higher version)
            if best_result.show.is_anime and not is_season_pack:
                sql_results = main_db_con.select(
                    "SELECT release_group, version FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?",
                    [best_result.indexerid, best_result.season, best_result.episode],
                )

                old_version = int(sql_results[0]["version"])
                old_release_group = sql_results[0]["release_group"]

                if -1 < old_version < best_result.version:
                    logger.info(_("Found new anime v{version} to replace existing v{old_version}").format(version=best_result.version, old_version=old_version))
                else:
                    continue

                if old_release_group != best_result.release_group:
                    logger.info(
                        "Skipping proper from release group: {release_group}, does not match existing release group: {old_release_group}".format(
                            release_group=best_result.release_group, old_release_group=old_release_group
                        )
                    )
                    continue

            history_age = sc_now() - datetime.timedelta(days=30)
            latest_resources = self._latest_history_resources(
                best_result.indexerid,
                best_result.season,
                None if is_season_pack else best_result.episode,
                best_result.quality,
                history_age,
            )
            best_result.history_resources = latest_resources
            matched_history = self._fingerprint_matching_history(best_result, is_season_pack, history_age, latest_resources)
            if is_season_pack:
                # Status-qualified episodes and history matches must be the same episodes.
                matched_history = {key: value for key, value in matched_history.items() if key[1] in status_episodes}
                best_result.history_resources = matched_history
                if len(matched_history) < 2:
                    logger.debug(_("Ignoring season pack {name} as fewer than two history releases share its remainder").format(name=best_result.name))
                    continue
            elif not matched_history:
                logger.debug(_("Ignoring {name} as it does not match the original history release").format(name=best_result.name))
                continue

            if best_result.indexerid == -1:
                continue

            if self._merge_selected_proper(final_propers, pack_episode_keys, best_result, is_season_pack, matched_history, selected_keys):
                logger.info(_("Found a proper that we need: {name}").format(name=best_result.name))

        return final_propers

    @staticmethod
    def _merge_selected_proper(final_propers, pack_episode_keys, best_result, is_season_pack, matched_history, selected_keys=None):
        """Keep a pack only for its matched episodes; leave unmatched episode propers in that season."""
        if selected_keys is None:
            selected_keys = {(item.indexerid, item.season, item.episode) for item in final_propers}

        if is_season_pack:
            matched_keys = {(best_result.indexerid, season, episode) for season, episode in matched_history}
            if len(matched_keys) < 2 or matched_keys & pack_episode_keys:
                return False
            pack_episode_keys.update(matched_keys)
            kept = []
            for item in final_propers:
                item_key = (item.indexerid, item.season, item.episode)
                if item_key in matched_keys:
                    selected_keys.discard(item_key)
                else:
                    kept.append(item)
            final_propers.clear()
            final_propers.extend(kept)
            final_propers.append(best_result)
            selected_keys.add((best_result.indexerid, best_result.season, best_result.episode))
            return True

        key = (best_result.indexerid, best_result.season, best_result.episode)
        if key in pack_episode_keys or key in selected_keys:
            return False
        final_propers.append(best_result)
        selected_keys.add(key)
        return True

    def _download_propers(self, proper_list):
        """
        Download proper (snatch it)

        :param proper_list:
        """

        for proper in proper_list:
            history_age = sc_now() - datetime.timedelta(days=30)
            is_season_pack = proper.episode < 1
            latest_resources = getattr(proper, "history_resources", None)
            if not isinstance(latest_resources, dict):
                latest_resources = self._latest_history_resources(
                    proper.indexerid,
                    proper.season,
                    None if is_season_pack else proper.episode,
                    proper.quality,
                    history_age,
                )

            anime = bool(getattr(getattr(proper, "show", None), "is_anime", False))
            if not latest_resources:
                prior_name, prior_group = self._episode_release_info(proper.indexerid, proper.season, proper.episode)
                if not is_season_pack and helpers.proper_matches_prior_release(
                    proper.name,
                    prior_name,
                    prior_group=prior_group,
                    quality=proper.quality,
                    prior_quality=proper.quality,
                    anime=anime,
                ):
                    latest_resources = {(proper.season, proper.episode): prior_name}
                else:
                    logger.info(_("Unable to find an original history entry for proper {name} so I'm not downloading it.").format(name=proper.name))
                    continue

            known_resources = list(latest_resources.values()) + self._all_history_resources(
                proper.indexerid,
                proper.season,
                None if is_season_pack else proper.episode,
                proper.quality,
            )
            if any(helpers.release_names_are_identical(resource, proper.name) for resource in known_resources):
                logger.debug(_("This proper is already in history, skipping it"))
                continue

            episode_objects = []
            for (season, episode), resource in latest_resources.items():
                stored_name, prior_group = self._episode_release_info(proper.indexerid, season, episode)
                prior_name = resource or stored_name
                if not helpers.proper_matches_prior_release(
                    proper.name,
                    prior_name,
                    require_episode=not is_season_pack,
                    prior_group=prior_group,
                    quality=proper.quality,
                    prior_quality=proper.quality,
                    anime=anime,
                ):
                    continue
                episode_object = proper.show.get_episode(season, episode)
                if episode_object:
                    episode_objects.append(episode_object)

            if is_season_pack and len(episode_objects) < 2:
                logger.debug(_("Ignoring season pack {name} because fewer than two matching history episodes").format(name=proper.name))
                continue
            if not episode_objects:
                logger.debug(_("Ignoring {name} because it does not match the original history release").format(name=proper.name))
                continue

            result = proper.provider.get_result(episode_objects, proper.url)
            result.show = proper.show
            result.name = proper.name
            result.quality = proper.quality
            result.release_group = proper.release_group
            result.version = proper.version
            result.content = proper.content

            snatch_episode(result, SNATCHED_PROPER)
            time.sleep(cpu_presets[settings.CPU_PRESET])

    @staticmethod
    def _latest_history_resources(indexerid, season, episode, quality, since):
        """Latest snatch/download resource per episode in the history window."""
        main_db_con = db.DBConnection()
        actions = ",".join(str(action) for action in Quality.SNATCHED + Quality.SNATCHED_BEST + Quality.SNATCHED_PROPER + Quality.DOWNLOADED)
        since_stamp = since.strftime(History.date_format)
        if episode is None or episode < 1:
            rows = main_db_con.select(
                "SELECT season, episode, resource FROM history "
                f"WHERE showid = ? AND season = ? AND quality = ? AND date >= ? AND action IN ({actions}) "
                "ORDER BY date DESC",
                [indexerid, season, quality, since_stamp],
            )
        else:
            rows = main_db_con.select(
                "SELECT season, episode, resource FROM history "
                f"WHERE showid = ? AND season = ? AND episode = ? AND quality = ? AND date >= ? AND action IN ({actions}) "
                "ORDER BY date DESC",
                [indexerid, season, episode, quality, since_stamp],
            )
        latest = {}
        for row in rows or []:
            key = (int(row["season"]), int(row["episode"]))
            if key in latest:
                continue
            latest[key] = row["resource"] or ""
        return latest

    def _all_history_resources(self, indexerid, season, episode, quality):
        """Every snatched or downloaded release name recorded for this episode quality."""
        actions = ",".join(str(action) for action in Quality.SNATCHED + Quality.SNATCHED_BEST + Quality.SNATCHED_PROPER + Quality.DOWNLOADED)
        if episode is None or episode < 1:
            rows = db.DBConnection().select(
                f"SELECT resource FROM history WHERE showid = ? AND season = ? AND quality = ? AND action IN ({actions})",
                [indexerid, season, quality],
            )
        else:
            rows = db.DBConnection().select(
                f"SELECT resource FROM history WHERE showid = ? AND season = ? AND episode = ? AND quality = ? AND action IN ({actions})",
                [indexerid, season, episode, quality],
            )
        return [row["resource"] or "" for row in rows or []]

    def _fingerprint_matching_history(self, proper, is_season_pack, since, latest=None):
        if not isinstance(latest, dict):
            latest = self._latest_history_resources(
                proper.indexerid,
                proper.season,
                None if is_season_pack else proper.episode,
                proper.quality,
                since,
            )
        matched = {}
        anime = bool(getattr(getattr(proper, "show", None), "is_anime", False))
        for key, resource in latest.items():
            stored_name, prior_group = self._episode_release_info(proper.indexerid, key[0], key[1])
            prior_name = resource or stored_name
            if helpers.proper_matches_prior_release(
                proper.name,
                prior_name,
                require_episode=not is_season_pack,
                prior_group=prior_group,
                quality=proper.quality,
                prior_quality=proper.quality,
                anime=anime,
            ):
                matched[key] = prior_name
        if not matched and not latest and not is_season_pack:
            prior_name, prior_group = self._episode_release_info(proper.indexerid, proper.season, proper.episode)
            if helpers.proper_matches_prior_release(
                proper.name,
                prior_name,
                prior_group=prior_group,
                quality=proper.quality,
                prior_quality=proper.quality,
                anime=anime,
            ):
                matched[(proper.season, proper.episode)] = prior_name or proper.name
        return matched

    @staticmethod
    def _episode_release_info(indexerid, season, episode):
        rows = db.DBConnection().select(
            "SELECT release_name, release_group FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?",
            [indexerid, season, episode],
        )
        if not rows:
            return "", ""
        return rows[0]["release_name"] or "", rows[0]["release_group"] or ""

    def _episode_release_name(self, indexerid, season, episode):
        return self._episode_release_info(indexerid, season, episode)[0]

    @staticmethod
    def _generic_name(name):
        return name.replace(".", " ").replace("-", " ").replace("_", " ").lower()

    @staticmethod
    def _set_last_proper_search(when):
        """
        Record last proper search in DB

        :param when: When was the last proper search
        """

        logger.debug(_("Setting the last Proper search in the DB to {when}").format(when=when))

        main_db_con = db.DBConnection()
        sql_results = main_db_con.select("SELECT last_proper_search FROM info")

        if not sql_results:
            main_db_con.action("INSERT INTO info (last_backlog, last_indexer, last_proper_search) VALUES (?,?,?)", [0, 0, str(when)])
        else:
            main_db_con.action("UPDATE info SET last_proper_search = ? WHERE 1", [str(when)])

    @staticmethod
    def _get_last_proper_search():
        """
        Find last proper search from DB
        """

        main_db_con = db.DBConnection()
        sql_results = main_db_con.select("SELECT last_proper_search FROM info")

        last_proper_search = datetime.date.min

        try:
            last_proper_search = datetime.date.fromordinal(int(sql_results[0]["last_proper_search"]))
        except Exception:
            pass

        return last_proper_search
