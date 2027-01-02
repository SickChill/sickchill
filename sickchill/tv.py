import datetime
import glob
import os.path
import re
import shutil
import stat
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from sqlite3 import OperationalError
from typing import Union
from weakref import WeakKeyDictionary
from xml.etree import ElementTree

from text_unidecode import unidecode

import sickchill
import sickchill.providers
import sickchill.show.scene_numbering
from sickchill import db, logger, notifiers, settings
from sickchill.common import (
    ARCHIVED,
    DOWNLOADED,
    FAILED,
    IGNORED,
    NAMING_DUPLICATE,
    NAMING_EXTEND,
    NAMING_LIMITED_EXTEND,
    NAMING_LIMITED_EXTEND_E_PREFIXED,
    NAMING_SEPARATED_REPEAT,
    SKIPPED,
    SNATCHED,
    SNATCHED_BEST,
    SNATCHED_PROPER,
    UNAIRED,
    UNKNOWN,
    WANTED,
    Overview,
    Quality,
    statusStrings,
    uses_absolute_numbering,
)
from sickchill.helper import helpers, network_timezones
from sickchill.helper.common import dateTimeFormat, episode_num, is_media_file, remove_extension, replace_extension, sanitize_filename, try_int
from sickchill.helper.exceptions import (
    CantRefreshShowException,
    CantRemoveShowException,
    CantUpdateShowException,
    EpisodeDeletedException,
    EpisodeNotFoundException,
    MultipleEpisodesInDatabaseException,
    MultipleShowObjectsException,
    MultipleShowsInDatabaseException,
    NoNFOException,
    ShowDirectoryNotFoundException,
    ShowNotFoundException,
)
from sickchill.helper.network_timezones import sc_now, sc_today
from sickchill.process import postProcessor
from sickchill.process.name_parser.parser import InvalidNameException, InvalidShowException, NameParser, name_parser_cache
from sickchill.show import subtitles
from sickchill.show.blackandwhitelist import BlackAndWhiteList
from sickchill.show.Show import Show

try:
    from send2trash import send2trash
except ModuleNotFoundError:

    def send2trash(path):
        if os.path.isfile(path):
            os.remove(path)
        elif os.path.isdir(path):
            shutil.rmtree(path)


# want_episode(known_status=STATUS_NOT_IN_DB) means the tv_episodes row is absent.
STATUS_NOT_IN_DB = object()
# ShowQueue waits on this call during add/update. Bound the wait so a hung TMDB
# request cannot stall later refreshes, renames, or removals.
_TMDB_RATING_TIMEOUT = 25


class DirtySetter(object):
    """A descriptor that forbids negative values"""

    def __init__(self, default):
        self.default = default
        self.data = WeakKeyDictionary()

    def __get__(self, instance, owner):
        try:
            return self.data.get(instance, self.default)
        except Exception:
            return None

    def __set__(self, instance, value):
        if value != self.data.get(instance):
            instance.dirty = True
            # Episodes record a generation so a batch write can see edits made after its snapshot.
            if hasattr(instance, "_mutation"):
                instance._mutation += 1

        self.data[instance] = value


class TVShow(object):
    indexerid = DirtySetter(0)
    indexer = DirtySetter(0)
    show_name = DirtySetter("")
    imdb_id = DirtySetter("")
    network = DirtySetter("")
    genre: list = DirtySetter([])
    classification = DirtySetter("")
    runtime = DirtySetter(0)
    imdb_info = DirtySetter({})
    quality = DirtySetter(int(settings.QUALITY_DEFAULT))
    season_folders = DirtySetter(int(settings.SEASON_FOLDERS_DEFAULT))
    status = DirtySetter("Unknown")
    airs = DirtySetter("")
    startyear = DirtySetter(0)
    paused = DirtySetter(0)
    subtitles = DirtySetter(int(settings.SUBTITLES_DEFAULT))
    subtitles_sc_metadata = DirtySetter(0)
    dvdorder = DirtySetter(0)
    # V4 episode list path segment: default, dvd, absolute, or platform type slug from TVDB
    seasons_order = DirtySetter("default")
    lang = DirtySetter("en")
    last_update_indexer = DirtySetter(1)
    rls_ignore_words = DirtySetter("")
    rls_require_words = DirtySetter("")
    rls_prefer_words = DirtySetter("")
    default_ep_status = DirtySetter(SKIPPED)
    custom_name = DirtySetter("")
    show_size = DirtySetter(0)

    def __init__(self, indexer, indexerid: int, lang="", db_row=None, imdb_row=None, next_airdate=None):
        self.dirty = True

        self.lock = threading.Lock()
        self.episodes = {}
        self._episodes_loaded = False
        self._episodes_generation = 0
        self._episodes_load_lock = threading.Lock()
        self.next_airdate = ""
        self.release_groups = None
        self.indexer = indexer
        self.indexerid = indexerid
        self.lang = lang

        self._location = ""
        self._anime = 0
        self._scene = 0
        self._sports = 0
        self._air_by_date = 0

        for show in list(settings.show_list):
            if show.indexerid == indexerid:
                logger.warning(f"Found and removing ghost show object for {indexerid} from settings.show_list")
                settings.show_list.remove(show)
                show.flush_episodes()
                break

        other_show = Show.find(settings.show_list, self.indexerid)
        if other_show is not None:
            raise MultipleShowObjectsException("Can't create a show if it already exists")

        if db_row is None and imdb_row is None:
            self.load_from_db()
        else:
            self.load_from_db(db_row=db_row, imdb_row=imdb_row)
        if next_airdate is not None:
            self.next_airdate = next_airdate

    def __refresh_if_changed(self, attribute: str, value) -> None:
        existing = getattr(self, f"_{attribute}")
        # if type(existing) is not type(value):
        #    logger.warning(f"Please report that TVShow.{attribute} was set with an incorrect value ({value})", exc_info=True, stack_info=True)
        if existing != value:
            setattr(self, f"_{attribute}", value)
            self.dirty = True
            """
            Refresh, update, delete, and pause logic moved here from Show.
            Show still exists for key validation, but above logic is now here.
            Also, having all of the logic that only acts on one class
            within the class itself makes it easier to find what methods exist.
            """
            # Note: do not enable this until we have a queue we can set these as pending and only do it when processing show lists are done
            # Show.refresh(self, True)

    @property
    def name(self) -> str:
        return self.custom_name or self.show_name

    @name.setter
    def name(self, value) -> None:
        self.show_name = value

    @property
    def is_anime(self) -> bool:
        return int(self.anime) > 0

    @property
    def anime(self) -> int:
        return self._anime

    @anime.setter
    def anime(self, value: int) -> None:
        previous = self._anime
        self.__refresh_if_changed("anime", value)
        # Searches parse without a show object, so the mode is not always in the cache key.
        if previous != self._anime:
            name_parser_cache.drop_show(self.indexer, self.indexerid)

    @property
    def is_sports(self) -> bool:
        return int(self.sports) > 0

    @property
    def sports(self) -> int:
        return self._sports

    @sports.setter
    def sports(self, value: int) -> None:
        self.__refresh_if_changed("sports", value)

    @property
    def is_scene(self) -> bool:
        return int(self.scene) > 0

    @property
    def scene(self) -> int:
        return self._scene

    @scene.setter
    def scene(self, value: int) -> None:
        self.__refresh_if_changed("scene", value)

    @property
    def air_by_date(self) -> int:
        return self._air_by_date

    @air_by_date.setter
    def air_by_date(self, value: int) -> None:
        self.__refresh_if_changed("air_by_date", value)

    @property
    def network_logo_name(self):
        # Match sc_network_timezones collectors: unidecode + replace /\: so the
        # filename is valid on disk. Empty after folding (Cyrillic/Hebrew names)
        # uses the same fallback as a missing network.
        stem = unidecode(self.network or "").lower().strip()
        stem = re.sub(r"[/\\:]+", " ", stem)
        stem = re.sub(r"\s+", " ", stem).strip()
        return stem or "nonetwork"

    @property
    def sort_name(self):
        return helpers.sortable_name(self.name)

    @property
    def resolved_seasons_order(self) -> str:
        """V4 episode-list season type slug for this show."""
        order = (self.seasons_order or "").strip().lower()
        if order:
            return order
        return "dvd" if self.dvdorder else "default"

    def apply_seasons_order(self, order: str | None) -> bool:
        """
        Set seasons_order and keep dvdorder in sync for legacy paths.
        Returns True if the value changed.
        """
        new_order = (order or "default").strip().lower() or "default"
        # TVDB "official" is aired order; store as default (path slug used for episodes)
        if new_order == "official":
            new_order = "default"
        previous = self.resolved_seasons_order
        if previous == "official":
            previous = "default"
        self.seasons_order = new_order
        self.dvdorder = 1 if new_order == "dvd" else 0
        return previous != new_order

    @property
    def idxr(self):
        return sickchill.indexer[self.indexer]

    @property
    def indexer_name(self):
        return self.idxr.name

    @property
    def network_image_url(self):
        return f"images/network/{self.network_logo_name}.png"

    def show_image_url(self, which):
        return settings.IMAGE_CACHE.image_url(self.indexerid, which)

    @property
    def location(self):
        # no dir check needed if missing show dirs are created during post-processing
        if settings.CREATE_MISSING_SHOW_DIRS or os.path.isdir(self._location):
            return self._location

        raise ShowDirectoryNotFoundException("Show folder doesn't exist, you shouldn't be using it")

    @location.setter
    def location(self, new_location):
        # Don't validate dir if user wants to add shows without creating a dir
        if settings.ADD_SHOWS_WO_DIR or os.path.isdir(new_location):
            if self._location != new_location:
                logger.debug(f"Setter sets Show location to {new_location}")
                self.dirty = True
            self._location = new_location
        else:
            raise NoNFOException("Invalid folder for the show!")

    @property
    def get_location(self):
        return self._location

    def flush_episodes(self):
        # The cache clear and the generation bump are one step. A scan that already
        # started cannot mark this cache complete after the bump.
        with self._episodes_load_lock:
            for current_season in self.episodes:
                self.episodes[current_season].clear()

            self.episodes.clear()
            self._episodes_generation += 1
            self._episodes_loaded = False

    def refresh(self, force: bool = False, front: bool = False) -> tuple[Union[str, None], "TVShow"]:
        """
        Refresh this show.
        :param force: Force update
        :param front: Prefer USER priority so UI-triggered refreshes run next
        :return: A tuple: an error message if not refreshed, the show self object
        """

        try:
            settings.showQueueScheduler.action.refresh_show(self, force, front=front)
            return None, self

        except CantRefreshShowException as exception:
            return str(exception), self

        except Exception as error:
            return str(error), self

    def update_tba_names(self) -> int:
        """
        Replace exact episode name "TBA" using the same V4 episode pull as a normal update.

        Finds library episodes named TBA with airdate on or before today+7 days, then
        re-fetches the show's episode list via the V4 indexer (translated titles +
        ``seasons_order`` season type) and applies non-TBA titles / related packet fields
        only for those rows. An episode that has already aired and is still UNAIRED or
        UNKNOWN is moved to the show default (or Skipped when older than SHOW_SKIP_OLDER),
        the same rule a non-force indexer load uses. Does not delete episodes or use the show queue.

        :return: Number of episodes updated
        """
        horizon = sc_today() + datetime.timedelta(days=7)
        horizon_ordinal = horizon.toordinal()

        main_db_con = db.DBConnection()
        tba_rows = main_db_con.select(
            "SELECT season, episode FROM tv_episodes WHERE showid = ? AND name = ? AND airdate IS NOT NULL AND airdate > 1 AND airdate <= ?",
            [self.indexerid, "TBA", horizon_ordinal],
        )

        if not tba_rows:
            logger.info(f"No TBA episode names in airdate window for {self.name}")
            return 0

        tba_set = {(int(row["season"]), int(row["episode"])) for row in tba_rows}
        logger.debug(
            f"TBA refresh for {self.name}: {len(tba_set)} candidate(s) with airdate on or before {horizon} "
            f"(V4 list, seasons_order={getattr(self, 'resolved_seasons_order', None) or 'default'})"
        )

        # One bulk V4 episode list (language + seasons_order), same path as force update
        try:
            self.idxr.clear_episode_cache(self.indexerid)
        except Exception as error:
            logger.debug(f"clear_episode_cache failed for {self.indexerid} during TBA refresh: {error}")

        try:
            indexer_eps = self.idxr.episodes(self) or []
        except Exception as error:
            logger.warning(f"TVDB episode list failed during TBA refresh for {self.name}: {error}")
            return 0

        tvdb_by_ep = {}
        for ep in indexer_eps:
            if not isinstance(ep, dict):
                continue
            try:
                s = int(ep.get("airedSeason"))
                e = int(ep.get("airedEpisodeNumber"))
            except (TypeError, ValueError):
                continue
            name = (ep.get("episodeName") or "").strip()
            if e is not None and name and name != "TBA":
                tvdb_by_ep[(s, e)] = ep

        updated_count = 0
        skipped_still_tba = 0
        sql_l = []

        for s, e in sorted(tba_set):
            packet = tvdb_by_ep.get((s, e))
            if not packet:
                skipped_still_tba += 1
                logger.debug(f"Still TBA / missing on TVDB: {self.name} {episode_num(s, e)}")
                continue

            try:
                ep_obj = self.get_episode(s, e)
            except Exception as error:
                logger.debug(f"Failed to load episode {self.name} {episode_num(s, e)}: {error}")
                continue

            if not ep_obj or ep_obj.name != "TBA":
                continue

            try:
                with ep_obj.lock:
                    if ep_obj.name != "TBA":
                        continue
                    old_name = ep_obj.name
                    changed_fields = ep_obj.apply_tba_indexer_packet(packet)
                    # Name/airdate can land while status is still the future UNAIRED set at add time.
                    if TVEpisode._promote_aired_unaired_status(ep_obj, force_all=False):
                        changed_fields.append("status")
                    if not changed_fields:
                        continue
                    sql = ep_obj.get_sql()
                    if sql:
                        sql_l.append(sql)
                    else:
                        ep_obj.save_to_db()
                    updated_count += 1
                    extra = [f for f in changed_fields if f != "name"]
                    if extra:
                        logger.debug(
                            f"Updated TBA episode {self.name} {episode_num(s, e)}: name {old_name!r} -> {ep_obj.name!r}; also set {', '.join(extra)} (TVDB)"
                        )
                    else:
                        logger.debug(f"Updated TBA episode {self.name} {episode_num(s, e)}: name {old_name!r} -> {ep_obj.name!r} (TVDB)")
            except Exception as error:
                logger.debug(f"Failed to update TBA data for {self.name} {episode_num(s, e)}: {error}")

        if sql_l:
            main_db_con.mass_action(sql_l)

        logger.info(f"Updated {updated_count} TBA episode(s) for {self.name} (still TBA on TVDB: {skipped_still_tba})")
        return updated_count

    def update(self, force: bool = False, front: bool = False) -> tuple[Union[str, None], "TVShow"]:
        """
        Update this show from indexer.
        Returns (error_message or None, self) to maintain consistent API.
        :param front: Prefer USER priority so UI-triggered updates run next
        """
        try:
            settings.showQueueScheduler.action.update_show(self, force, front=front)
            return None, self

        except CantUpdateShowException as exception:
            return str(exception), self

        except Exception as error:
            return str(error), self

    def delete(self, remove_files: bool = False) -> tuple[Union[str, None], "TVShow"]:
        """
        Delete this show.
        Returns (error_message or None, self) to maintain consistent API.
        """
        try:
            settings.showQueueScheduler.action.remove_show(self, remove_files)
            return None, self

        except CantRemoveShowException as exception:
            return str(exception), self

        except Exception as error:
            return str(error), self

    def pause(self, pause: Union[bool, None] = None) -> tuple[Union[str, None], "TVShow"]:
        """
        Pause or unpause this show.
        Returns (error_message or None, self) to maintain consistent API.
        """
        old_paused = self.paused
        try:
            if pause is None:
                self.paused = not self.paused
            else:
                self.paused = pause

            self.save_to_db()
            return None, self

        except Exception as error:
            self.paused = old_paused
            return str(error), self

    def get_all_episodes(self, season=None, has_location=False):
        # detect multi-episodes
        params = [self.indexerid]
        # Rows without a season or episode number are invalid; the startup sanity check reports them.
        sql_selection = "SELECT season, episode, location FROM tv_episodes WHERE showid = ? AND season IS NOT NULL AND episode IS NOT NULL"

        if season is not None:
            sql_selection += " AND season = ?"
            params.append(season)

        if has_location:
            sql_selection += " AND location != ''"

        # need ORDER episode ASC to rename multi-episodes in order S01E01-02
        sql_selection += " ORDER BY season ASC, episode ASC"

        main_db_con = db.DBConnection()
        results = main_db_con.select(sql_selection, params)

        episodes_by_location = {}
        for cur_result in results:
            location = cur_result["location"]
            if location:
                episodes_by_location.setdefault((int(cur_result["season"]), os.path.normpath(location)), []).append(int(cur_result["episode"]))

        episode_rows = self.episode_rows_by_season_episode()
        ep_list = []
        for cur_result in results:
            season_number = int(cur_result["season"])
            episode_number = int(cur_result["episode"])
            cur_ep = self.get_episode(season_number, episode_number, db_row=episode_rows.get((season_number, episode_number)))
            if not cur_ep:
                continue

            cur_ep.related_episodes = []
            if cur_ep.location:
                related_episodes = episodes_by_location.get((cur_ep.season, os.path.normpath(cur_ep.location)), [])
                if len(related_episodes) > 1:
                    # if there is a location, check if it's a multi-episode and put them in related_episodes
                    for related_episode in related_episodes:
                        if related_episode == cur_ep.episode:
                            continue
                        related_ep = self.get_episode(cur_ep.season, related_episode, db_row=episode_rows.get((cur_ep.season, related_episode)))
                        if related_ep and related_ep not in cur_ep.related_episodes:
                            cur_ep.related_episodes.append(related_ep)
            ep_list.append(cur_ep)

        return ep_list

    def get_episode(
        self, season=None, episode=None, ep_file=None, nfo_create=False, absolute_number=None, allow_indexer: bool = True, db_row=None
    ) -> Union["TVEpisode", None]:
        season = try_int(season, None)
        episode = try_int(episode, None)
        absolute_number = try_int(absolute_number, None)

        if season in self.episodes and episode in self.episodes[season] and self.episodes[season][episode]:
            return self.episodes[season][episode]

        # if we get an anime get the real season and episode
        if self.is_anime and absolute_number and not season and not episode:
            main_db_con = db.DBConnection()
            # Rows without an episode number are invalid; the startup sanity check reports them.
            sql = "SELECT season, episode FROM tv_episodes WHERE showid = ? AND absolute_number = ? AND season != 0 AND episode IS NOT NULL"
            sql_results = main_db_con.select(sql, [self.indexerid, absolute_number])

            if len(sql_results) == 1:
                episode = int(sql_results[0]["episode"])
                season = int(sql_results[0]["season"])
                logger.debug("Found episode by absolute number {absolute} which is {ep}".format(absolute=absolute_number, ep=episode_num(season, episode)))
            elif len(sql_results) > 1:
                logger.error("Multiple entries for absolute number: {absolute} in show: {name} found ".format(absolute=absolute_number, name=self.name))

                return None
            else:
                logger.debug(f"No entries for absolute number: {absolute_number} in show: {self.name} found.")
                return None

        # Every episode has a season and an episode number (specials are season 0). Never create one without.
        if season is None or episode is None:
            logger.debug(f"Not creating an episode without a season or episode number for {self.name}: season={season}, episode={episode}")
            return None

        if season not in self.episodes:
            self.episodes[season] = {}

        if not self.episodes[season].get(episode):
            if nfo_create:
                return None

            if ep_file:
                ep = TVEpisode(self, season, episode, ep_file, allow_indexer=allow_indexer, db_row=db_row)
            else:
                ep = TVEpisode(self, season, episode, allow_indexer=allow_indexer, db_row=db_row)

            if ep:
                self.episodes[season][episode] = ep

        return self.episodes[season][episode]

    def should_update(self, update_date=None):
        """
        Check current show last and next episode air date
        Decide if we should update Ended status
        """
        if update_date is None:
            update_date = sc_today()

        # if show is not 'Ended' always update (status 'Continuing')
        if self.status == "Continuing":
            return True

        grace_period = datetime.timedelta(days=30)

        last_airdate = datetime.date.min

        # get the last aired episode and compare against grace period
        main_db_con = db.DBConnection()
        sql_result = main_db_con.select(
            "SELECT IFNULL(MAX(airdate), 0) as last_aired FROM tv_episodes WHERE showid = ? AND season > 0 AND airdate > 1 AND status > 1", [self.indexerid]
        )

        if sql_result and sql_result[0]["last_aired"] != 0:
            last_airdate = datetime.date.fromordinal(sql_result[0]["last_aired"])
            if (update_date - grace_period) <= last_airdate <= (update_date + grace_period):
                return True

        # get next unaired episode and compare against grace period
        sql_result = main_db_con.select(
            "SELECT IFNULL(MIN(airdate), 0) as airing_next FROM tv_episodes WHERE showid = ? AND season > 0 AND airdate > 1 AND status = 1", [self.indexerid]
        )

        if sql_result and sql_result[0]["airing_next"] != 0:
            next_airdate = datetime.date.fromordinal(sql_result[0]["airing_next"])
            if next_airdate <= (update_date + grace_period):
                return True

        last_update_indexer = datetime.date.fromordinal(self.last_update_indexer)

        # Check between 30 and 450 days
        return bool(update_date - last_airdate < datetime.timedelta(days=450) and update_date - last_update_indexer > datetime.timedelta(days=30))

    def write_show_nfo(self):
        result = False

        if not os.path.isdir(self._location):
            logger.info(f"{self.indexerid}: Show dir doesn't exist, skipping NFO generation")
            return False

        logger.debug(f"{self.indexerid}: Writing NFOs for show")
        for cur_provider in settings.metadata_provider_dict.values():
            result = cur_provider.create_show_metadata(self) or result

        return result

    def write_metadata(self, show_only=False, fetch_images=True):
        if not os.path.isdir(self._location):
            logger.info(f"{self.indexerid}: Show dir doesn't exist, skipping NFO generation")
            return

        # Artwork from indexer is loaded on add (or when the user picks images).
        # Refresh/update should not re-pull posters/banners/fanart from TVDB.
        if fetch_images:
            self.get_images()

        self.write_show_nfo()

        if not show_only:
            self.write_episode_nfos()

    def write_episode_nfos(self):
        if not os.path.isdir(self._location):
            logger.info(f"{self.indexerid}: Show dir doesn't exist, skipping NFO generation")
            return

        logger.debug(f"{self.indexerid}: Writing NFOs for all episodes")

        main_db_con = db.DBConnection()
        sql_results = main_db_con.select("SELECT season, episode FROM tv_episodes WHERE showid = ? AND location != ''", [self.indexerid])

        for epResult in sql_results:
            logger.debug("{id}: Retrieving/creating episode {ep}".format(id=self.indexerid, ep=episode_num(epResult["season"], epResult["episode"])))
            current_episode = self.get_episode(epResult["season"], epResult["episode"])
            if not current_episode:
                continue

            current_episode.create_meta_files()

    def update_metadata(self):
        if not os.path.isdir(self._location):
            logger.info(f"{self.indexerid}: Show dir doesn't exist, skipping NFO generation")
            return False

        result = False

        if not os.path.isdir(self._location):
            logger.info(f"{self.indexerid}: Show dir doesn't exist, skipping NFO generation")
            return False

        logger.info(f"{self.indexerid}: Updating NFOs for show with new indexer info")
        for cur_provider in settings.metadata_provider_dict.values():
            result = cur_provider.update_show_indexer_metadata(self) or result

        return result

    def load_episodes_from_dir(self):
        """Find all media files in the show folder and create episodes"""

        if not os.path.isdir(self._location):
            logger.debug(f"{self.indexerid}: Show dir doesn't exist, not loading episodes from disk")
            return

        logger.debug(f"{self.indexerid}: Loading all episodes from the show directory {self._location}")

        media_files = helpers.list_media_files(self._location)
        logger.debug(f"{self.indexerid}: Found {len(media_files)} media file(s) under {self._location}")

        # create TVEpisodes from each media file if possible
        sql_l = []
        for media_file in media_files:
            logger.debug("{tvdbid}: Creating episode from {filename}".format(tvdbid=str(self.indexerid), filename=os.path.basename(media_file)))
            current_episode = None
            try:
                current_episode = self.make_ep_from_file(media_file)
            except (ShowNotFoundException, EpisodeNotFoundException) as error:
                media_file_name = os.path.basename(media_file)
                logger.error(f"Episode {media_file_name} returned an exception: {error}")
                continue
            except EpisodeDeletedException:
                logger.debug("The episode deleted itself when I tried making an object for it")

            if current_episode is None:
                continue

            # see if we should save the release name in the db
            ep_filename = os.path.basename(current_episode.location)
            ep_filename = os.path.splitext(ep_filename)[0]

            # show is already known — do not hit indexers during refresh dir scan
            try:
                parse_result = NameParser(False, show_object=self, try_indexers=False).parse(ep_filename)
            except (InvalidNameException, InvalidShowException):
                parse_result = None

            if " " not in ep_filename and parse_result and parse_result.release_group:
                logger.debug(f"Name {ep_filename} gave release group of {parse_result.release_group}, seems valid")
                current_episode.release_name = ep_filename
                current_episode.release_group = parse_result.release_group

            # store the reference in the show
            if current_episode is not None:
                if self.subtitles:
                    try:
                        current_episode.refresh_subtitles()
                    except Exception:
                        logger.error(f"{self.indexerid}: Could not refresh subtitles")
                        logger.debug(traceback.format_exc())

                sql_l.append(current_episode.get_sql())

        if sql_l:
            main_db_con = db.DBConnection()
            main_db_con.mass_action(sql_l)

    def load_episodes_from_db(self):
        logger.debug("Loading all episodes from the database")
        scanned_episodes = {}
        with self._episodes_load_lock:
            generation = self._episodes_generation

        try:
            main_db_con = db.DBConnection()
            # Rows without a season or episode number are invalid; the startup sanity check reports them.
            sql = "SELECT * FROM tv_episodes JOIN tv_shows WHERE showid = indexer_id and showid = ? AND season IS NOT NULL AND episode IS NOT NULL"
            sql_results = main_db_con.select(sql, [self.indexerid])
        except OperationalError as error:
            logger.error(f"Could not load episodes from the DB. Error: {error}")
            return scanned_episodes

        showid = None
        show_name = None

        for result in sql_results:
            season = int(result["season"])
            episode = int(result["episode"])
            showid = int(result["showid"])
            show_name = str(result["show_name"])

            if season not in scanned_episodes:
                logger.debug(f"{showid}: Starting {show_name} load of season: {season}")
                scanned_episodes[season] = {}

            logger.debug(f"{showid}: Loading {show_name} {episode_num(season, episode)} from the DB")

            try:
                cached = self.episodes.get(season, {}).get(episode)
                if cached:
                    episode_object = cached
                    # Unsaved edits live on a dirty episode. Reloading the row would discard them.
                    with episode_object.lock:
                        if not episode_object.dirty:
                            episode_object.load_from_db(season, episode, row=result)
                else:
                    episode_object = self.get_episode(season, episode, db_row=result)
                if not episode_object:
                    raise EpisodeNotFoundException

                scanned_episodes[season][episode] = True
            except EpisodeDeletedException:
                logger.debug(f"{showid}: Tried loading {show_name} {episode_num(season, episode)} from the DB that should have been deleted, skipping it")
                continue

        if show_name and showid:
            logger.debug(f"{showid}: Finished loading all episodes for {show_name} from the DB")

        with self._episodes_load_lock:
            if generation == self._episodes_generation:
                self._episodes_loaded = True
        return scanned_episodes

    def load_episodes_from_indexer(self, force_all: bool = False):
        logger.debug(_("{show_id}: Loading all episodes from {indexer_name}...").format(show_id=self.indexerid, indexer_name=self.indexer_name))

        # Always refresh this show's episode cache for a new load cycle
        try:
            self.idxr.clear_episode_cache(self.indexerid)
        except Exception as error:
            logger.debug(f"clear_episode_cache failed for {self.indexerid}: {error}")

        scanned_episodes = {}
        applied = 0
        skipped_unchanged = 0
        sql_l = []
        written = []
        existing_rows = {}
        preload_ok = True
        try:
            for row in db.DBConnection().select(
                # Rows without a season or episode number are invalid; the startup sanity check reports them.
                "SELECT season, episode, episode_id, subtitles FROM tv_episodes WHERE showid = ? AND season IS NOT NULL AND episode IS NOT NULL",
                [self.indexerid],
            ):
                existing_rows[(int(row["season"]), int(row["episode"]))] = row
        except OperationalError as error:
            logger.error(f"Could not preload episode ids for {self.indexerid}: {error}")
            preload_ok = False

        for indexer_episode in self.idxr.episodes(self):
            if indexer_episode["airedSeason"] not in scanned_episodes:
                scanned_episodes[indexer_episode["airedSeason"]] = {}

            season_episode = indexer_episode["airedSeason"], indexer_episode["airedEpisodeNumber"]
            try:
                episode = self.get_episode(*season_episode)
                if not episode:
                    raise EpisodeNotFoundException
            except EpisodeNotFoundException:
                logger.info(
                    "{id}: {indexer} object for {ep} is incomplete, skipping this episode".format(
                        id=self.indexerid, indexer=self.indexer_name, ep=episode_num(*season_episode)
                    )
                )
                continue
            else:
                try:
                    with episode.lock:
                        result = episode.load_from_indexer(
                            indexer_episode["airedSeason"],
                            indexer_episode["airedEpisodeNumber"],
                            force_all=force_all,
                            indexer_episode=indexer_episode,
                        )
                        if result is False:
                            continue
                        if episode.dirty:
                            # get_sql() returns one mass_action unit: [statement, parameters].
                            # Append the unit as a whole — do not extend, which would flatten
                            # statement and params into alternating items and break mass_action
                            # (sqlite "near 'U': syntax error" when the first char of UPDATE is executed).
                            if preload_ok:
                                existing_row = existing_rows.get((int(episode.season), int(episode.episode)), False)
                                # Absent in the preload is not proof the row is still absent. Recheck before INSERT OR IGNORE.
                                sql = episode.get_sql() if existing_row is False else episode.get_sql(existing_row=existing_row)
                            else:
                                sql = episode.get_sql()
                            if sql:
                                sql_l.append(sql)
                                written.append((episode, episode._mutation))
                            applied += 1
                        else:
                            skipped_unchanged += 1
                except EpisodeDeletedException:
                    logger.info("The episode was deleted, skipping the rest of the load")
                    continue

            scanned_episodes[indexer_episode["airedSeason"]][indexer_episode["airedEpisodeNumber"]] = True

        if sql_l:
            results = db.DBConnection().mass_action(sql_l)
            for (saved, generation), result in zip(written, results or []):
                updated = getattr(result, "rowcount", 0) or 0
                with saved.lock:
                    # A later edit, or an INSERT OR IGNORE that did not change a row, still needs a write.
                    if updated > 0 and saved._mutation == generation:
                        saved.dirty = False

        # Done updating save last update date (show-level ordinal for ended-show interval)
        self.last_update_indexer = sc_now().toordinal()

        self.save_to_db()

        logger.debug(
            "{id}: Indexer episode load finished — applied {applied}, unchanged/skipped {skipped}".format(
                id=self.indexerid, applied=applied, skipped=skipped_unchanged
            )
        )

        return scanned_episodes

    def get_images(self):
        fanart_result = poster_result = banner_result = False
        season_posters_result = season_banners_result = season_all_poster_result = season_all_banner_result = False

        for cur_provider in settings.metadata_provider_dict.values():
            fanart_result = cur_provider.create_fanart(self) or fanart_result
            poster_result = cur_provider.create_poster(self) or poster_result
            banner_result = cur_provider.create_banner(self) or banner_result

            season_posters_result = cur_provider.create_season_posters(self) or season_posters_result
            season_banners_result = cur_provider.create_season_banners(self) or season_banners_result
            season_all_poster_result = cur_provider.create_season_all_poster(self) or season_all_poster_result
            season_all_banner_result = cur_provider.create_season_all_banner(self) or season_all_banner_result

        return (
            fanart_result
            or poster_result
            or banner_result
            or season_posters_result
            or season_banners_result
            or season_all_poster_result
            or season_all_banner_result
        )

    def make_ep_from_file(self, filepath):
        """make a TVEpisode object from a media file"""

        if not os.path.isfile(filepath):
            logger.info(f"{self.indexerid}: That isn't even a real file dude... {filepath}")
            return None

        basename = os.path.basename(filepath)
        logger.debug(f"{self.indexerid}: Creating episode object from {filepath}")
        # Refresh/dir scan already knows the show — avoid indexer search hangs (try_indexers=False)
        logger.debug(f"{self.indexerid}: NameParser starting for {basename} (try_indexers=False)")

        try:
            parse_result = NameParser(show_object=self, try_indexers=False, parse_method=("normal", "anime")[self.is_anime]).parse(
                filepath, skip_scene_detection=True
            )
        except (InvalidNameException, InvalidShowException) as error:
            logger.debug(f"{self.indexerid}: NameParser failed for {basename}: {error}")
            return None

        logger.debug(f"{self.indexerid}: NameParser finished for {basename}")

        episodes = [ep for ep in parse_result.episode_numbers if ep is not None]
        if not episodes:
            logger.info(f"{self.indexerid}: parse_result: {parse_result}")
            logger.info(f"{self.indexerid}: No episode number found in {filepath}, ignoring it")
            return None

        # for now let's assume that any episode in the show dir belongs to that show
        season = parse_result.season_number if parse_result.season_number is not None else 1
        root_episode = None

        sql_l = []
        for current_episode in episodes:
            logger.debug(f"{self.indexerid}: {filepath} parsed to {self.name} {episode_num(season, current_episode)}")

            check_quality_again = False
            same_file = False

            logger.debug(f"{self.indexerid}: get_episode for {episode_num(season, current_episode)}")
            # Dir/refresh scan is local-only: do not contact the indexer for missing metadata
            episode = self.get_episode(season, current_episode, allow_indexer=False)
            if not episode:
                try:
                    episode = self.get_episode(season, current_episode, filepath, allow_indexer=False)
                    if not episode:
                        raise EpisodeNotFoundException
                except EpisodeNotFoundException:
                    logger.error(f"{self.indexerid}: Unable to figure out what this file is, skipping {filepath}")
                    continue

            else:
                # if there is a new file associated with this ep then re-check the quality
                if episode.location and os.path.normpath(episode.location) != os.path.normpath(filepath):
                    logger.debug(
                        f"{self.indexerid}: The old episode had a different file associated with it, re-checking the quality using the new filename {filepath}"
                    )
                    check_quality_again = True

                logger.debug(f"{self.indexerid}: Setting location / reading file size for {basename}")
                with episode.lock:
                    old_size = episode.file_size
                    episode.location = filepath
                    # if the sizes are the same then it's probably the same file
                    same_file = old_size and episode.file_size == old_size
                    episode.check_for_meta_files()
                logger.debug(f"{self.indexerid}: Location/size done for {basename} size={episode.file_size}")

            logger.debug(f"{self.indexerid}: episode object ready for {episode_num(season, current_episode)}")

            if root_episode is None:
                root_episode = episode
            else:
                if episode not in root_episode.related_episodes:
                    with root_episode.lock:
                        root_episode.related_episodes.append(episode)

            # if it's a new file then
            if not same_file:
                with episode.lock:
                    episode.release_name = ""
                    episode.release_group = ""

            # if they replace a file on me, I'll make some attempt at re-checking the quality unless I know it's the same file
            if check_quality_again and not same_file:
                new_quality = Quality.nameQuality(filepath, self.is_anime)
                logger.debug(
                    f"{self.indexerid}: Since this file has been renamed, I checked {filepath} and found quality {Quality.qualityStrings[new_quality]}"
                )

                with episode.lock:
                    episode.status = Quality.compositeStatus(DOWNLOADED, new_quality)

            # check for status/quality changes as long as it's a new file
            elif not same_file and is_media_file(filepath) and episode.status not in Quality.DOWNLOADED + Quality.ARCHIVED + [IGNORED]:
                old_status, old_quality = Quality.splitCompositeStatus(episode.status)
                new_quality = Quality.nameQuality(filepath, self.is_anime)

                new_status = None

                # if it was snatched and now exists then set the status correctly
                if old_status == SNATCHED and old_quality <= new_quality:
                    logger.debug(
                        f"{self.indexerid}: This ep used to be snatched with quality {Quality.qualityStrings[old_quality]} but a "
                        f"file exists with quality {Quality.qualityStrings[new_quality]} so I'm setting the status to DOWNLOADED"
                    )
                    new_status = DOWNLOADED

                # if it was snatched proper, and we found a higher quality one then allow the status change
                elif old_status == SNATCHED_PROPER and old_quality < new_quality:
                    logger.debug(
                        f"{self.indexerid}: This ep used to be snatched proper with quality {Quality.qualityStrings[old_quality]} "
                        f"but a file exists with quality {Quality.qualityStrings[new_quality]} so I'm setting the status to DOWNLOADED"
                    )
                    new_status = DOWNLOADED

                elif old_status not in (SNATCHED, SNATCHED_PROPER):
                    new_status = DOWNLOADED

                if new_status is not None:
                    with episode.lock:
                        logger.debug(
                            f"{self.indexerid}: We have an associated file, so setting the status from {episode.status} "
                            f"to DOWNLOADED/{Quality.statusFromName(filepath, anime=self.is_anime)}"
                        )
                        episode.status = Quality.compositeStatus(new_status, new_quality)

            # Archived means the file was missing. A file found on re-scan restores Downloaded,
            # including when the same path and size are already stored.
            if is_media_file(filepath) and episode.status in Quality.ARCHIVED:
                restored_quality = Quality.nameQuality(filepath, self.is_anime)
                with episode.lock:
                    if episode.status in Quality.ARCHIVED and is_media_file(filepath):
                        _, archived_quality = Quality.splitCompositeStatus(episode.status)
                        if restored_quality in (Quality.NONE, Quality.UNKNOWN):
                            restored_quality = archived_quality
                        logger.debug(
                            f"{self.indexerid}: Found {filepath} for an archived episode, setting the status to "
                            f"DOWNLOADED/{Quality.qualityStrings[restored_quality]}"
                        )
                        episode.status = Quality.compositeStatus(DOWNLOADED, restored_quality)

            with episode.lock:
                sql_l.append(episode.get_sql())

        if sql_l:
            main_db_con = db.DBConnection()
            main_db_con.mass_action(sql_l)

        # creating metafiles on the root should be good enough
        if root_episode:
            with root_episode.lock:
                root_episode.create_meta_files()

        return root_episode

    def load_from_db(self, db_row=None, imdb_row=None):
        """Get Indexer information from database"""

        main_db_con = None
        if db_row is None:
            main_db_con = db.DBConnection(row_type="dict")
            sql_results = main_db_con.select("SELECT * FROM tv_shows WHERE indexer_id = ?", [self.indexerid])
        else:
            sql_results = [db_row]

        if len(sql_results) > 1:
            raise MultipleShowsInDatabaseException()
        elif not sql_results:
            return
        else:
            self.indexer = int(sql_results[0]["indexer"] or 0)

            if not self.show_name:
                self.name = sql_results[0]["show_name"]
            if not self.custom_name:
                self.custom_name = sql_results[0]["custom_name"]
            if not self.network:
                self.network = sql_results[0]["network"]
            if not self.genre:
                self.genre = [x.strip() for x in sql_results[0]["genre"].split("|") if x.strip()]

            if not self.classification:
                self.classification = sql_results[0]["classification"]

            self.runtime = sql_results[0]["runtime"]

            self.status = sql_results[0]["status"]
            if self.status is None:
                self.status = "Unknown"

            self.airs = sql_results[0]["airs"]
            if self.airs is None:
                self.airs = ""

            self.startyear = int(sql_results[0]["startyear"] or 0)
            self.air_by_date = int(sql_results[0]["air_by_date"] or 0)
            self.anime = int(sql_results[0]["anime"] or 0)
            self.sports = int(sql_results[0]["sports"] or 0)
            self.scene = int(sql_results[0]["scene"] or 0)
            self.subtitles = int(sql_results[0]["subtitles"] or 0)
            self.dvdorder = int(sql_results[0]["dvdorder"] or 0)
            # seasons_order: prefer column; fall back from legacy dvdorder for pre-migration rows
            try:
                raw_order = sql_results[0]["seasons_order"]
            except (KeyError, IndexError, TypeError):
                raw_order = None
            if raw_order is None or (isinstance(raw_order, str) and not raw_order.strip()):
                self.seasons_order = "dvd" if self.dvdorder else "default"
            else:
                self.seasons_order = str(raw_order).strip().lower() or "default"
            self.quality = int(sql_results[0]["quality"] or UNKNOWN)
            self.season_folders = int(not int(sql_results[0]["flatten_folders"] or 0))
            self.paused = int(sql_results[0]["paused"] or 0)
            self.paused = int(sql_results[0]["paused"] or 0)

            self._location = sql_results[0]["location"]

            if not self.lang:
                self.lang = sql_results[0]["lang"]

            self.last_update_indexer = sql_results[0]["last_update_indexer"]

            self.rls_ignore_words = sql_results[0]["rls_ignore_words"]
            self.rls_require_words = sql_results[0]["rls_require_words"]
            self.rls_prefer_words = sql_results[0]["rls_prefer_words"]

            self.default_ep_status = int(sql_results[0]["default_ep_status"] or SKIPPED)

            if sql_results[0]["imdb_id"] and not self.imdb_id:
                self.imdb_id = sql_results[0]["imdb_id"]

            if self.is_anime:
                self.release_groups = BlackAndWhiteList(self.indexerid)

            self.subtitles_sc_metadata = int(sql_results[0]["sub_use_sr_metadata"] or 0)

            try:
                self.show_size = int(sql_results[0]["show_size"] or 0)
            except (KeyError, IndexError, TypeError):
                self.show_size = 0

        if imdb_row is None and db_row is None:
            if main_db_con is None:
                main_db_con = db.DBConnection(row_type="dict")
            info_rows = main_db_con.select("SELECT * FROM imdb_info WHERE indexer_id = ?", [self.indexerid])
            info = dict(info_rows[0]) if info_rows else {}
        elif imdb_row is None:
            info = {}
        else:
            info = dict(imdb_row)
        try:
            tmdb_id = int(info.get("tmdb_id") or 0)
        except (TypeError, ValueError):
            tmdb_id = 0
        # Older rows kept the TMDB id in certificates until the 44.9 upgrade copied it.
        if not tmdb_id:
            raw_tmdb_id = str(info.get("certificates") or "").strip()
            if raw_tmdb_id.isdigit():
                tmdb_id = int(raw_tmdb_id)
        if tmdb_id:
            info["tmdb_id"] = tmdb_id
        self.imdb_info = info

        self.dirty = False
        return True

    def load_from_indexer(self):
        logger.debug(f"{self.indexerid}: Loading show info from {self.indexer_name}")

        indexer_show = sickchill.indexer.series(self)
        if not indexer_show or not indexer_show.seriesName:
            raise AttributeError(f"Found {self.indexerid}, but attribute 'seriesName' was empty.")

        self.name = indexer_show.seriesName.strip()
        self.classification = getattr(indexer_show, "classification", "Scripted")
        self.genre = getattr(indexer_show, "genre", [])
        self.network = getattr(indexer_show, "network", "")
        self.runtime = getattr(indexer_show, "runtime", "")

        self.imdb_id = getattr(indexer_show, "imdbId", "")
        if not self.imdb_id:
            self.imdb_id = helpers.imdb_from_tvdbid_on_tvmaze(self.indexerid)
        self.check_imdb_id()

        country = getattr(indexer_show, "countryCode", "") or ""
        if country:
            info = dict(self.imdb_info or {})
            info["country_codes"] = country
            self.imdb_info = info

        if hasattr(indexer_show, "airsDayOfWeek") and hasattr(indexer_show, "airsTime"):
            if indexer_show.airsTime and indexer_show.airsDayOfWeek:
                self.airs = f"{indexer_show.airsDayOfWeek} {indexer_show.airsTime}".strip()
            else:
                self.airs = self.airs.strip() if self.airs else ""

        if self.airs is None:
            self.airs = ""

        if hasattr(indexer_show, "firstAired") and indexer_show.firstAired:
            self.startyear = int(indexer_show.firstAired.split("-")[0])

        self.status = getattr(indexer_show, "status", "Unknown")

    def check_imdb_id(self):
        """Ensure IMDb ID is in full 'tt' format"""
        if not self.imdb_id:
            return

        # Remove any non-digit characters first
        clean_id = re.sub(r"\D", "", self.imdb_id)

        if clean_id:
            self.imdb_id = "tt" + clean_id
        else:
            self.imdb_id = ""

    def load_tmdb_rating(self):
        """Refresh the show's audience score from TMDB using the TVDB id.

        Country of origin comes from TheTVDB during ``load_from_indexer``.
        IMDb title metadata is not collected.
        """
        from sickchill.show.tmdbLists import TMDBListsError, TMDBMissingKeyError, fetch_series_votes

        logger.debug(f"{self.indexerid}: Refreshing TMDB rating")
        executor = ThreadPoolExecutor(max_workers=1)
        future = None
        try:
            future = executor.submit(fetch_series_votes, self.indexerid)
            found = future.result(timeout=_TMDB_RATING_TIMEOUT)
        except FuturesTimeoutError:
            if future is not None:
                future.cancel()
            logger.info(f"{self.indexerid}: TMDB rating timed out after {_TMDB_RATING_TIMEOUT}s")
            return
        except TMDBMissingKeyError as error:
            logger.info(f"{self.indexerid}: TMDB rating skipped: {error}")
            return
        except TMDBListsError as error:
            logger.info(f"{self.indexerid}: TMDB rating failed: {error}")
            return
        except Exception as error:
            logger.info(f"{self.indexerid}: TMDB rating failed: {error}")
            return
        finally:
            # Do not wait for a hung TMDB worker; ShowQueue has to continue.
            executor.shutdown(wait=False, cancel_futures=True)

        if not found:
            logger.debug(f"{self.indexerid}: No TMDB votes for this TVDB id")
            return

        rating, votes, tmdb_id = found
        info = dict(self.imdb_info or {})
        info["rating"] = f"{rating:.1f}"
        info["votes"] = int(votes)
        if tmdb_id:
            info["tmdb_id"] = int(tmdb_id)
        self.imdb_info = info
        logger.debug(f"{self.indexerid}: TMDB rating {info['rating']} from {info['votes']} votes")

    def load_imdb_info(self):
        """Compatibility wrapper. Show metadata no longer comes from IMDb."""
        self.load_tmdb_rating()

    def next_episode(self):
        """Return ordinal airdate of the next UNAIRED/WANTED episode (cached).

        Refresh when the cache is empty or the cached day has been reached. Using
        ``>=`` (not only ``>``) matters on air day: once S01Ex leaves UNAIRED/WANTED,
        the next call must advance to S01Ex+1 instead of keeping today's ordinal and
        hiding later episodes from the schedule query.
        """
        current_date = sc_today().toordinal()
        if not self.next_airdate or current_date >= try_int(self.next_airdate):
            main_db_con = db.DBConnection()
            sql_results = main_db_con.select(
                "SELECT airdate, season, episode FROM tv_episodes WHERE showid = ? AND airdate >= ? AND status IN (?,?) ORDER BY airdate LIMIT 1",
                [self.indexerid, sc_today().toordinal(), UNAIRED, WANTED],
            )

            self.next_airdate = sql_results[0]["airdate"] if sql_results else ""

        return self.next_airdate

    def delete_show(self, full=False):
        main_db_con = db.DBConnection()

        episodes_locations = main_db_con.select("SELECT location FROM tv_episodes WHERE showid = ? AND location != ''", [self.indexerid])

        sql_l = [
            ["DELETE FROM tv_episodes WHERE showid = ?", [self.indexerid]],
            ["DELETE FROM tv_shows WHERE indexer_id = ?", [self.indexerid]],
            ["DELETE FROM imdb_info WHERE indexer_id = ?", [self.indexerid]],
            ["DELETE FROM xem_refresh WHERE indexer_id = ?", [self.indexerid]],
            ["DELETE FROM scene_numbering WHERE indexer_id = ?", [self.indexerid]],
            ["DELETE FROM history WHERE showid = ?", [self.indexerid]],
            ["DELETE FROM indexer_mapping WHERE indexer_id = ?", [self.indexerid]],
            ["DELETE FROM blacklist WHERE show_id = ?", [self.indexerid]],
            ["DELETE FROM whitelist WHERE show_id = ?", [self.indexerid]],
        ]

        main_db_con.mass_action(sql_l)
        sickchill.show.scene_numbering.invalidate_scene_numbering_cache(self.indexerid, self.indexer)

        cache_db_con = db.DBConnection("cache.db")
        sql_l = [
            ["DELETE FROM scene_exceptions WHERE indexer_id = ?", [self.indexerid]],
            ["DELETE FROM scene_names WHERE indexer_id = ?", [self.indexerid]],
            ["DELETE FROM results WHERE indexerid = ?", [self.indexerid]],
        ]

        cache_db_con.mass_action(sql_l)

        # Drop process-global name cache entries for this show (DB rows already deleted)
        from sickchill.show import name_cache

        name_cache.drop_indexer(self.indexerid)

        for provider in sickchill.providers.__all__:
            if cache_db_con.has_table(provider) and cache_db_con.has_column(provider, "indexerid"):
                cache_db_con.action("delete from {} WHERE indexerid = ?".format(provider), [self.indexerid])

        failed_db_con = db.DBConnection("failed.db")
        sql_l = [
            ["DELETE FROM history WHERE showid = ?", [self.indexerid]],
        ]

        failed_db_con.mass_action(sql_l)

        action = ("delete", "trash")[settings.TRASH_REMOVE_SHOW]

        # remove self from show list
        if self in settings.show_list:
            settings.show_list.remove(self)

        self.flush_episodes()

        # clear the cache
        image_cache_dir = os.path.join(settings.CACHE_DIR, "images")
        for cache_file in glob.glob(os.path.join(glob.escape(image_cache_dir), f"{self.indexerid}.*")):
            logger.info(f"Attempt to {action} cache file {cache_file}")
            try:
                if settings.TRASH_REMOVE_SHOW:
                    send2trash(cache_file)
                else:
                    os.remove(cache_file)

            except OSError as error:
                logger.warning(f"Unable to {action} {cache_file}: {error}")

        # remove entire show folder
        if full:
            try:
                logger.info(f"Attempt to {action} show folder {self._location}")
                # check first the read-only attribute
                file_attribute = os.stat(self.location)[0]
                if not file_attribute & stat.S_IWRITE:
                    # File is read-only, so make it writeable
                    logger.debug(f"Attempting to make writeable the read only folder {self._location}")
                    try:
                        os.chmod(self.location, stat.S_IWRITE)
                    except OSError as error:
                        logger.warning(f"Unable to change permissions of {self._location}: {error}")

                shows_in_folder = main_db_con.select(
                    "SELECT location from tv_shows WHERE location LIKE ? AND indexer_id != ?", ["{}%".format(self.location), self.indexerid]
                )

                num_shows_in_folder = len(shows_in_folder)
                if num_shows_in_folder:
                    logger.info(
                        "Cannot delete the show folder from disk, because this location is the root dir for {num} other shows!".format(num=num_shows_in_folder)
                    )
                    logger.info("Deleting individual episodes. There may be some related files or folders left behind afterwards.")
                    for ep_file in episodes_locations:
                        path_ep_file = Path(ep_file["location"])
                        for show_file in path_ep_file.parent.glob(f"{path_ep_file.stem}.*"):
                            logger.info(f"Attempt to {action} related file {show_file}")
                            try:
                                if settings.TRASH_REMOVE_SHOW:
                                    send2trash(show_file)
                                else:
                                    os.remove(show_file)
                            except OSError as error:
                                logger.warning(f"Unable to {action} {show_file}: {error}")
                else:
                    if settings.TRASH_REMOVE_SHOW:
                        send2trash(self.location)
                    else:
                        shutil.rmtree(self.location)

                    action_string = ("Deleted", "Trashed")[settings.TRASH_REMOVE_SHOW]
                    logger.info(f"{action_string} show folder {self._location}")

            except ShowDirectoryNotFoundException:
                logger.warning(f"Show folder does not exist, no need to {action} {self._location}")
            except OSError as error:
                logger.warning(f"Unable to {action} {self._location}: {error}")

        if settings.USE_TRAKT and settings.TRAKT_SYNC_WATCHLIST:
            logger.debug(f"Removing show: indexerid {self.indexerid}, Title {self.name} from Watchlist")
            notifiers.trakt_notifier.update_watchlist(self, update="remove")

    def populate_cache(self):
        logger.debug(f"Checking & filling cache for show {self.name}")
        settings.IMAGE_CACHE.fill_cache(self)

    def refresh_dir(self):
        if not os.path.isdir(self._location) and not settings.CREATE_MISSING_SHOW_DIRS:
            logger.info(
                "Show dir does not exist, and `create missing show dirs` is disabled. Skipping refresh (statuses will not be updated): {}".format(
                    self._location
                )
            )
            return False

        # load from dir
        self.load_episodes_from_dir()

        # run through all locations from DB, check that they exist
        logger.debug(f"{self.indexerid}: Loading all episodes with a location from the database")

        main_db_con = db.DBConnection()
        # Rows without a season or episode number are invalid; the startup sanity check reports them.
        sql_results = main_db_con.select(
            "SELECT season, episode, location FROM tv_episodes WHERE showid = ? AND location != '' AND season IS NOT NULL AND episode IS NOT NULL",
            [self.indexerid],
        )

        sql_l = []
        for result in sql_results:
            current_location = os.path.normpath(result["location"])
            season = int(result["season"])
            episode = int(result["episode"])

            try:
                episode_object = self.get_episode(season, episode)
                if not episode_object:
                    raise EpisodeDeletedException
            except EpisodeDeletedException:
                logger.debug("The episode was deleted while we were refreshing it, moving on to the next one")
                continue

            # if the path doesn't exist or if it's not in our show dir
            if not os.path.isfile(current_location) or not os.path.normpath(current_location).startswith(os.path.normpath(self._location)):
                # check if downloaded files still exist, update our data if this has changed
                if not settings.SKIP_REMOVED_FILES:
                    with episode_object.lock:
                        # if it used to have a file associated with it, and it doesn't anymore then set it to settings.EP_DEFAULT_DELETED_STATUS
                        if episode_object.status in Quality.DOWNLOADED:
                            if settings.EP_DEFAULT_DELETED_STATUS == ARCHIVED:
                                old_status_, old_quality = Quality.splitCompositeStatus(episode_object.status)
                                new_status = Quality.compositeStatus(ARCHIVED, old_quality)
                            else:
                                new_status = settings.EP_DEFAULT_DELETED_STATUS

                            logger.debug(
                                "{id}: Location for {ep} doesn't exist, removing it and changing our status to {status}".format(
                                    id=self.indexerid, ep=episode_num(season, episode), status=statusStrings[new_status]
                                )
                            )
                            episode_object.status = new_status
                            episode_object.subtitles = []
                            episode_object.subtitles_searchcount = 0
                            episode_object.subtitles_lastsearch = str(datetime.datetime.min)
                        episode_object.location = ""
                        episode_object.has_nfo = False
                        episode_object.has_tbn = False
                        episode_object.release_name = ""
                        episode_object.release_group = ""

                        sql_l.append(episode_object.get_sql())
                else:
                    logger.info(f"Skipping updating removed file because `skip removed files` is enabled: {current_location}")

        if sql_l:
            main_db_con = db.DBConnection()
            main_db_con.mass_action(sql_l)

    def recalculate_show_size(self):
        """Set show_size from unique episode locations and persist once."""
        main_db_con = db.DBConnection()
        sql_results = main_db_con.select(
            "SELECT COALESCE(SUM(ep_size), 0) AS show_size FROM ("
            "SELECT MAX(file_size) AS ep_size FROM tv_episodes "
            "WHERE showid = ? AND IFNULL(location, '') != '' GROUP BY location"
            ")",
            [self.indexerid],
        )
        self.show_size = int((sql_results[0]["show_size"] if sql_results else 0) or 0)
        self.save_to_db()

    def download_subtitles(self):
        if not os.path.isdir(self._location):
            logger.debug(f"{self.indexerid}: Show dir doesn't exist, can't download subtitles")
            return

        logger.debug(f"{self.indexerid}: Downloading subtitles")

        try:
            episodes = self.get_all_episodes(has_location=True)
            if not episodes:
                logger.debug(f"{self.indexerid}: No episodes to download subtitles for {self.name}")
                return

            for episode in episodes:
                episode.download_subtitles()

        except Exception:
            logger.debug(f"{self.indexerid}: Error occurred when downloading subtitles for {self.name}")
            logger.error(traceback.format_exc())

    def save_to_db(self):
        if not self.dirty:
            return

        logger.debug("{0:d}: Saving to database: {1}".format(self.indexerid, self.name))

        control_value_dict = {"indexer_id": self.indexerid}
        new_value_dict = {
            "indexer": self.indexer,
            "show_name": self.show_name,
            "custom_name": self.custom_name,
            "location": self._location,
            "network": self.network,
            "genre": "|".join(self.genre) if isinstance(self.genre, list) else self.genre,
            "classification": self.classification,
            "runtime": self.runtime,
            "quality": self.quality,
            "airs": self.airs,
            "status": self.status,
            "flatten_folders": int(not self.season_folders),
            "paused": self.paused,
            "air_by_date": self.air_by_date,
            "anime": self.anime,
            "scene": self.scene,
            "sports": self.sports,
            "subtitles": self.subtitles,
            "dvdorder": self.dvdorder,
            "seasons_order": (self.seasons_order or "default").strip().lower() or "default",
            "startyear": self.startyear,
            "lang": self.lang,
            "imdb_id": self.imdb_id,
            "last_update_indexer": self.last_update_indexer,
            "rls_ignore_words": self.rls_ignore_words,
            "rls_require_words": self.rls_require_words,
            "rls_prefer_words": self.rls_prefer_words,
            "default_ep_status": self.default_ep_status,
            "sub_use_sr_metadata": self.subtitles_sc_metadata,
            "show_size": int(self.show_size or 0),
        }

        main_db_con = db.DBConnection()
        main_db_con.upsert("tv_shows", new_value_dict, control_value_dict)

        if self.imdb_info:
            genres = "|".join(self.genre) if isinstance(self.genre, list) else (self.genre or "")
            if not genres:
                genres = self.imdb_info.get("genres") or ""
            try:
                votes = int(self.imdb_info.get("votes") or 0)
            except (TypeError, ValueError):
                votes = 0
            try:
                tmdb_id = int(self.imdb_info.get("tmdb_id") or 0)
            except (TypeError, ValueError):
                tmdb_id = 0
            certificates = self.imdb_info.get("certificates") or ""
            if str(certificates).strip().isdigit():
                certificates = ""
            info_values = {
                "imdb_id": self.imdb_id or self.imdb_info.get("imdb_id") or "",
                "tmdb_id": tmdb_id,
                "title": self.name or self.imdb_info.get("title") or "",
                "year": self.startyear or self.imdb_info.get("year") or 0,
                "akas": self.imdb_info.get("akas") or "",
                "runtimes": self.runtime or self.imdb_info.get("runtimes") or "",
                "genres": genres or "",
                "countries": self.imdb_info.get("countries") or "",
                "country_codes": self.imdb_info.get("country_codes") or "",
                "certificates": certificates,
                "rating": "" if self.imdb_info.get("rating") in (None, "") else str(self.imdb_info.get("rating")),
                "votes": votes,
                "last_update": self.imdb_info.get("last_update") or sc_today().toordinal(),
            }
            main_db_con.upsert("imdb_info", info_values, control_value_dict)

    def __str__(self):
        info_list = [
            f"indexerid: {self.indexerid}",
            f"indexer: {self.indexer}",
            f"name: {self.name}",
            f"location: {self._location}",
            f"status: {self.status}",
            f"startyear: {self.startyear}",
            f"classification: {self.classification}",
            f"runtime: {self.runtime}",
            f"quality: {self.quality}",
            f"scene: {self.is_scene}",
            f"sports: {self.is_sports}",
            f"anime: {self.is_anime}",
        ]
        if self.network:
            info_list.append(f"network: {self.network}")
        if self.airs:
            info_list.append(f"airs: {self.airs}")
        if self.genre:
            info_list.append(f"genre: {'|'.join(self.genre)}")
        return "\n".join(info_list)

    @staticmethod
    def qualities_to_string(qualities=None):
        return ", ".join([Quality.qualityStrings[quality] for quality in qualities or [] if quality and quality in Quality.qualityStrings]) or "None"

    def episode_rows_by_season_episode(self):
        """Return ``{(season, episode): row}`` for this show, including joined tv_shows columns."""
        main_db_con = db.DBConnection()
        rows = main_db_con.select(
            # Rows without a season or episode number are invalid; the startup sanity check reports them.
            "SELECT * FROM tv_episodes JOIN tv_shows WHERE showid = indexer_id and showid = ? AND season IS NOT NULL AND episode IS NOT NULL",
            [self.indexerid],
        )
        return {(int(row["season"]), int(row["episode"])): row for row in rows}

    def load_episode_statuses(self, pairs):
        """Return ``{(season, episode): status}`` for pairs. Missing rows map to ``STATUS_NOT_IN_DB``."""
        unique = []
        seen = set()
        for season, episode in pairs:
            key = (int(season), int(episode))
            if key not in seen:
                seen.add(key)
                unique.append(key)

        found = {}
        if not unique:
            return found

        main_db_con = db.DBConnection()
        # Two bound values per pair, plus showid. Stay under SQLite's default variable limit.
        chunk_size = 300
        for start in range(0, len(unique), chunk_size):
            part = unique[start : start + chunk_size]
            clauses = " OR ".join(["(season = ? AND episode = ?)"] * len(part))
            params = [self.indexerid]
            for season, episode in part:
                params.extend((season, episode))
            rows = main_db_con.select(
                f"SELECT season, episode, status FROM tv_episodes WHERE showid = ? AND ({clauses})",
                params,
            )
            for row in rows:
                found[(int(row["season"]), int(row["episode"]))] = int(row["status"])

        return {key: found.get(key, STATUS_NOT_IN_DB) for key in unique}

    def want_episode(self, season, episode, quality, manual_search=False, down_cur_quality=False, known_status=None, release_name=None):
        allowed_qualities, preferred_qualities = Quality.splitQuality(self.quality)
        logger.debug(
            f"Any,Best = [ {self.qualities_to_string(allowed_qualities)} ] [ {self.qualities_to_string(preferred_qualities)} ]"
            f" Found = [ {self.qualities_to_string([quality])} ]"
        )

        if quality not in allowed_qualities + preferred_qualities or quality is UNKNOWN:
            logger.debug(
                "Don't want this quality, ignoring found result for {name} {ep} with quality {quality}".format(
                    name=self.name, ep=episode_num(season, episode), quality=Quality.qualityStrings[quality]
                )
            )
            return False

        if known_status is None:
            main_db_con = db.DBConnection()
            sql_results = main_db_con.select(
                "SELECT status FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?", [self.indexerid, season, episode]
            )
            known_status = int(sql_results[0]["status"]) if sql_results else STATUS_NOT_IN_DB

        if known_status is STATUS_NOT_IN_DB:
            logger.debug(
                "Unable to find a matching episode in database, ignoring found result for {name} {ep} with quality {quality}".format(
                    name=self.name, ep=episode_num(season, episode), quality=Quality.qualityStrings[quality]
                )
            )
            return False

        ep_status = int(known_status)
        ep_status_text = statusStrings[ep_status]

        if ep_status in Quality.ARCHIVED + [UNAIRED, SKIPPED, IGNORED] and not manual_search:
            logger.debug(
                "Existing episode status is '{status}', ignoring found result for {name} {ep} with quality {quality}".format(
                    status=ep_status_text, name=self.name, ep=episode_num(season, episode), quality=Quality.qualityStrings[quality]
                )
            )
            return False

        cur_status_, cur_quality = Quality.splitCompositeStatus(ep_status)

        if ep_status in (WANTED, SKIPPED, UNKNOWN, FAILED):
            logger.debug(
                "Existing episode status is '{status}', getting found result for {name} {ep} with quality {quality}".format(
                    status=ep_status_text, name=self.name, ep=episode_num(season, episode), quality=Quality.qualityStrings[quality]
                )
            )
            return True
        elif manual_search and ((down_cur_quality and quality >= cur_quality) or (not down_cur_quality and quality != cur_quality)):
            logger.debug(
                "Usually ignoring found result, but forced search allows the quality, getting found result for {name} {ep} with quality {quality}".format(
                    name=self.name, ep=episode_num(season, episode), quality=Quality.qualityStrings[quality]
                )
            )
            return True

        snatched_or_downloaded = Quality.DOWNLOADED + Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST
        # Preferred qualities are final. With no Preferred list, any Allowed quality is final.
        final_qualities = preferred_qualities or allowed_qualities
        if ep_status in snatched_or_downloaded and cur_quality in final_qualities:
            if release_name and quality == cur_quality and self._matching_proper_wanted(season, episode, quality, release_name):
                logger.debug(
                    "Found a matching proper for final quality {existing_quality}, getting found result for {name} {ep}".format(
                        existing_quality=Quality.qualityStrings[cur_quality],
                        name=self.name,
                        ep=episode_num(season, episode),
                    )
                )
                return True
            logger.debug(
                "Episode already exists with final quality {existing_quality}, ignoring found result for {name} {ep} with quality {new_quality}".format(
                    existing_quality=Quality.qualityStrings[cur_quality],
                    name=self.name,
                    ep=episode_num(season, episode),
                    new_quality=Quality.qualityStrings[quality],
                )
            )
            return False

        if ep_status in snatched_or_downloaded and quality in preferred_qualities and cur_quality not in preferred_qualities:
            logger.debug(
                "Episode already exists with quality {existing_quality} but the found result"
                " quality {new_quality} is wanted more, getting found result for {name} {ep}".format(
                    existing_quality=Quality.qualityStrings[cur_quality],
                    new_quality=Quality.qualityStrings[quality],
                    name=self.name,
                    ep=episode_num(season, episode),
                )
            )
            return True
        elif ep_status in snatched_or_downloaded and not preferred_qualities and quality in allowed_qualities and cur_quality not in allowed_qualities:
            logger.debug(
                "Episode already exists with quality {existing_quality}, which is not allowed,"
                " getting found result for {name} {ep} with quality {new_quality}".format(
                    existing_quality=Quality.qualityStrings[cur_quality],
                    new_quality=Quality.qualityStrings[quality],
                    name=self.name,
                    ep=episode_num(season, episode),
                )
            )
            return True
        elif cur_quality == Quality.UNKNOWN and manual_search:
            logger.debug(
                "Episode already exists but quality is Unknown, getting found result for {name} {ep} with quality {quality}".format(
                    name=self.name, ep=episode_num(season, episode), quality=Quality.qualityStrings[quality]
                )
            )
            return True
        else:
            logger.debug(
                "Episode already exists with quality {existing_quality} and the found result has same/lower quality,"
                " ignoring found result for {name} {ep} with quality {new_quality}".format(
                    existing_quality=Quality.qualityStrings[cur_quality],
                    name=self.name,
                    ep=episode_num(season, episode),
                    new_quality=Quality.qualityStrings[quality],
                )
            )
        return False

    def _matching_proper_wanted(self, season, episode, quality, release_name):
        """Accept a PROPER/REPACK of the current final release when proper searching is enabled."""
        if not getattr(settings, "DOWNLOAD_PROPERS", False):
            return False
        from sickchill.helper import helpers

        main_db_con = db.DBConnection()
        rows = main_db_con.select(
            "SELECT release_name, release_group, status FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?",
            [self.indexerid, season, episode],
        )
        prior_name = (rows[0]["release_name"] if rows else "") or ""
        prior_group = (rows[0]["release_group"] if rows else "") or ""
        ep_status, _quality = Quality.splitCompositeStatus(int(rows[0]["status"])) if rows else (None, None)
        pending_snatch = ep_status in (SNATCHED, SNATCHED_PROPER, SNATCHED_BEST)
        if pending_snatch or not prior_name:
            actions = ",".join(str(action) for action in Quality.SNATCHED + Quality.SNATCHED_BEST + Quality.SNATCHED_PROPER + Quality.DOWNLOADED)
            history = main_db_con.select(
                "SELECT resource FROM history WHERE showid = ? AND season = ? AND episode = ? AND quality = ? "
                f"AND action IN ({actions}) ORDER BY date DESC LIMIT 1",
                [self.indexerid, season, episode, quality],
            )
            if history:
                prior_name = history[0]["resource"] or prior_name
        actions = ",".join(str(action) for action in Quality.SNATCHED + Quality.SNATCHED_BEST + Quality.SNATCHED_PROPER + Quality.DOWNLOADED)
        history_rows = main_db_con.select(
            f"SELECT resource FROM history WHERE showid = ? AND season = ? AND episode = ? AND quality = ? AND action IN ({actions})",
            [self.indexerid, season, episode, quality],
        )
        if any(helpers.release_names_are_identical(row["resource"], release_name) for row in history_rows or []):
            return False
        return helpers.proper_matches_prior_release(
            release_name,
            prior_name,
            prior_group=prior_group,
            quality=quality,
            prior_quality=quality,
            anime=bool(getattr(self, "is_anime", False) or getattr(self, "anime", False)),
        )

    def get_overview(self, episode_status, backlog=False):
        """
        Get the Overview status from the Episode status

        param epStatus: an Episode status
        return: an Overview status
        """

        ep_status = try_int(episode_status) or UNKNOWN

        if ep_status == WANTED:
            return Overview.WANTED
        if ep_status in (UNAIRED, UNKNOWN):
            return Overview.UNAIRED
        if ep_status in (SKIPPED, IGNORED):
            return Overview.SKIPPED
        if ep_status in Quality.ARCHIVED:
            return Overview.GOOD
        if ep_status in Quality.FAILED:
            return Overview.WANTED
        if ep_status in Quality.SNATCHED:
            return Overview.SNATCHED
        if ep_status in Quality.SNATCHED_PROPER:
            return Overview.SNATCHED_PROPER
        if ep_status in Quality.SNATCHED_BEST:
            return Overview.SNATCHED_BEST
        if ep_status in Quality.DOWNLOADED:
            allowed_qualities, preferred_qualities = Quality.splitQuality(self.quality)
            ep_status, cur_quality = Quality.splitCompositeStatus(ep_status)

            if cur_quality not in allowed_qualities + preferred_qualities and not backlog:
                return Overview.QUAL
            if preferred_qualities and cur_quality not in preferred_qualities and not backlog:
                return Overview.QUAL

            return Overview.GOOD
        else:
            logger.error(f"Could not parse episode status into a valid overview status: {episode_status}")

    def __getstate__(self):
        d = dict(self.__dict__)
        del d["lock"]
        del d["_episodes_load_lock"]
        return d

    def __setstate__(self, d):
        d["lock"] = threading.Lock()
        d["_episodes_load_lock"] = threading.Lock()
        self.__dict__.update(d)


class TVEpisode(object):
    name = DirtySetter("")
    season = DirtySetter(None)
    episode = DirtySetter(None)
    absolute_number = DirtySetter(0)
    description = DirtySetter("")
    subtitles = DirtySetter(list())
    subtitles_searchcount = DirtySetter(0)
    subtitles_lastsearch = DirtySetter(str(datetime.datetime.min))
    airdate = DirtySetter(datetime.date.min)
    has_nfo = DirtySetter(False)
    has_tbn = DirtySetter(False)
    status = DirtySetter(UNKNOWN)
    indexerid = DirtySetter(0)
    file_size = DirtySetter(0)
    release_name = DirtySetter("")
    is_proper = DirtySetter(False)
    version = DirtySetter(0)
    release_group = DirtySetter("")
    indexer = DirtySetter(1)
    startyear = DirtySetter("")
    # TVDB episode lastUpdated (unix); used to skip no-op indexer rewrites (Phase 2)
    last_update_indexer = DirtySetter(0)

    def __init__(self, show: TVShow, season, episode, ep_file="", allow_indexer: bool = True, db_row=None):
        self._mutation = 0
        self.season: int = season
        self.episode: int = episode
        self._location = ep_file
        self.startyear = ""

        # setting any of the above sets the dirty flag
        self.dirty = True

        self.show: TVShow = show
        self.indexer = self.show.indexer

        self.scene_season: int = 0
        self.scene_episode: int = 0
        self.scene_absolute_number = 0

        self._release_group: str = ""

        self.lock = threading.Lock()

        self.specify_episode(self.season, self.episode, allow_indexer=allow_indexer, db_row=db_row)

        self.related_episodes = []

        self.check_for_meta_files()

        self.wantedQuality = []

    @property
    def location(self):
        return self._location

    @location.setter
    def location(self, new_location):
        # Only log when the path actually changes — load_from_db during daily search
        if self._location != new_location:
            if new_location != "":
                logger.debug(f"Setter sets Episode location to {new_location}")
            self.dirty = True
            self._mutation += 1

        self._location = new_location

        if new_location and os.path.isfile(new_location):
            self.file_size = os.path.getsize(new_location)
        else:
            self.file_size = 0

    @property
    def idxr(self):
        return self.show.idxr

    @property
    def indexer_name(self):
        return self.show.indexer_name

    @property
    def episode_number(self):
        return episode_num(self.season, self.episode)

    @property
    def x_format(self):
        return f"{self.season}x{self.episode}"

    @property
    def dash_format(self):
        return "-".join(map(str, self.sorted_episode_list))

    @property
    def sorted_episode_list(self):
        return sorted(set([self.episode] + [x.episode for x in self.related_episodes]))

    @property
    def min_max_episode_list(self):
        sorted_list = self.sorted_episode_list
        if len(sorted_list) == 1:
            return self.sorted_episode_list

        return [min(sorted_list), max(sorted_list)]

    def refresh_subtitles(self):
        """Look for subtitles files and refresh the subtitles property"""
        self.subtitles, save_subtitles = subtitles.refresh_subtitles(self)
        if save_subtitles:
            self.save_to_db()

    def download_subtitles(self, force_lang=None):
        if not os.path.isfile(self.location):
            logger.debug(
                "{id}: Episode file doesn't exist, can't download subtitles for {ep}".format(id=self.show.indexerid, ep=episode_num(self.season, self.episode))
            )
            return

        if not subtitles.needs_subtitles(self.subtitles, force_lang):
            logger.debug(
                "Episode already has all needed subtitles, skipping episode {ep} of show {show}".format(
                    ep=episode_num(self.season, self.episode), show=self.show.name
                )
            )
            return

        logger.debug(
            "Checking subtitle candidates for {show} {ep} ({location})".format(
                show=self.show.name, ep=episode_num(self.season, self.episode), location=os.path.basename(self.location)
            )
        )

        self.subtitles, new_subtitles = subtitles.download_subtitles(self, force_lang)

        self.subtitles_searchcount += 1
        self.subtitles_lastsearch = sc_now().strftime(dateTimeFormat)
        self.save_to_db()

        if new_subtitles:
            subtitle_list = ", ".join([subtitles.name_from_code(code) for code in new_subtitles])
            logger.debug(
                "{id}: Downloaded {subtitles} subtitles for {show} {ep}".format(
                    id=self.show.indexerid, subtitles=subtitle_list, show=self.show.name, ep=episode_num(self.season, self.episode)
                )
            )

            notifiers.notify_subtitle_download(self.pretty_name, subtitle_list)
        else:
            logger.debug(
                "{id}: No subtitles downloaded for {show} {ep}".format(id=self.show.indexerid, show=self.show.name, ep=episode_num(self.season, self.episode))
            )

        return new_subtitles

    def check_for_meta_files(self):
        old_has_nfo = self.has_nfo
        old_has_tbn = self.has_tbn

        cur_nfo = False
        cur_tbn = False

        # check for nfo and tbn
        if os.path.isfile(self.location):
            for cur_provider in settings.metadata_provider_dict.values():
                if cur_provider.episode_metadata:
                    new_result = cur_provider.has_episode_metadata(self)
                else:
                    new_result = False
                cur_nfo = new_result or cur_nfo

                if cur_provider.episode_thumbnails:
                    new_result = cur_provider.has_episode_thumb(self)
                else:
                    new_result = False
                cur_tbn = new_result or cur_tbn

        self.has_nfo = cur_nfo
        self.has_tbn = cur_tbn

        # if either setting has changed return true, if not return false
        return old_has_nfo != self.has_nfo or old_has_tbn != self.has_tbn

    def specify_episode(self, season, episode, allow_indexer: bool = True, db_row=None):
        sql_results = self.load_from_db(season, episode, row=db_row)

        if not sql_results and os.path.isfile(self.location):
            # only load from NFO if we didn't load from DB
            try:
                self.load_from_nfo(self.location)
            except NoNFOException:
                logger.error(f"{self.show.indexerid}: There was an error loading the NFO for episode {episode_num(season, episode)}")

            # if we tried loading it from NFO and didn't find the NFO, try the Indexers
            # (unless caller requested local-only, e.g. refresh dir scan)
            if not self.has_nfo:
                result = None
                if allow_indexer:
                    try:
                        result = self.load_from_indexer(season, episode)
                    except EpisodeDeletedException:
                        result = None

                # if we failed SQL *and* NFO, Indexers then fail
                if not result:
                    raise EpisodeNotFoundException("Couldn't find episode {ep}".format(ep=episode_num(season, episode)))

    def load_from_db(self, season, episode, row=None):
        if row is None:
            main_db_con = db.DBConnection()
            sql = "SELECT * FROM tv_episodes JOIN tv_shows WHERE showid = indexer_id and showid = ? AND season = ? AND episode = ?"
            sql_results = main_db_con.select(sql, [self.show.indexerid, season, episode])
        else:
            sql_results = [row]

        if len(sql_results) > 1:
            raise MultipleEpisodesInDatabaseException("Your DB has two records for the same show somehow.")
        elif not sql_results:
            logger.debug("{id}: Episode {ep} not found in the database".format(id=self.show.indexerid, ep=episode_num(season, episode)))
            return False
        else:
            self.dirty = True

            # Reset episode object state before populating
            self.name = ""
            self.description = ""
            self.subtitles = []
            self.subtitles_searchcount = 0
            self.subtitles_lastsearch = str(datetime.datetime.min)
            existing_location = self._location
            self._location = existing_location or ""
            self.file_size = 0
            self.release_name = ""
            self.release_group = ""
            self._release_group = ""

            if sql_results[0]["name"]:
                self.name = sql_results[0]["name"]

            self.season = season
            self.episode = episode
            self.absolute_number = try_int(sql_results[0]["absolute_number"])
            self.description = sql_results[0]["description"] or ""
            if sql_results[0]["subtitles"] and sql_results[0]["subtitles"]:
                self.subtitles = sql_results[0]["subtitles"].split(",")
            self.subtitles_searchcount = int(sql_results[0]["subtitles_searchcount"])
            self.subtitles_lastsearch = sql_results[0]["subtitles_lastsearch"]
            self.airdate = datetime.date.fromordinal(int(sql_results[0]["airdate"]))
            self.status = int(sql_results[0]["status"] or -1)
            self.startyear = str(sql_results[0]["startyear"] or "")

            db_location = sql_results[0]["location"]
            db_file_size = try_int(sql_results[0]["file_size"], 0)
            normalized_db_location = os.path.normpath(db_location) if db_location else ""
            normalized_existing = os.path.normpath(self._location) if self._location else ""

            # Don't overwrite an in-memory location. Trust a recorded DB size when the path is unchanged.
            if normalized_db_location and not normalized_existing:
                self._location = normalized_db_location
                if db_file_size:
                    self.file_size = db_file_size
                elif os.path.isfile(normalized_db_location):
                    self.file_size = os.path.getsize(normalized_db_location)
            elif normalized_existing:
                if normalized_db_location and normalized_existing == normalized_db_location and db_file_size:
                    self.file_size = db_file_size
                elif os.path.isfile(self._location):
                    self.file_size = os.path.getsize(self._location)

            self.indexerid = int(sql_results[0]["indexerid"])
            self.indexer = int(sql_results[0]["indexer"])

            sickchill.show.scene_numbering.xem_refresh(self.show.indexerid, self.show.indexer)

            self.scene_season = try_int(sql_results[0]["scene_season"])
            self.scene_episode = try_int(sql_results[0]["scene_episode"])
            self.scene_absolute_number = try_int(sql_results[0]["scene_absolute_number"])

            if self.scene_absolute_number == 0:
                self.scene_absolute_number = sickchill.show.scene_numbering.get_scene_absolute_numbering(
                    self.show.indexerid, self.show.indexer, self.absolute_number
                )

            if self.scene_season == 0 or self.scene_episode == 0:
                self.scene_season, self.scene_episode = sickchill.show.scene_numbering.get_scene_numbering(
                    self.show.indexerid, self.show.indexer, self.season, self.episode
                )

            if sql_results[0]["release_name"] is not None:
                self.release_name = sql_results[0]["release_name"]

            if sql_results[0]["is_proper"]:
                self.is_proper = int(sql_results[0]["is_proper"])

            if sql_results[0]["version"]:
                self.version = int(sql_results[0]["version"])

            if sql_results[0]["release_group"] is not None:
                self.release_group = sql_results[0]["release_group"]

            try:
                self.last_update_indexer = try_int(sql_results[0]["last_update_indexer"], 0)
            except (KeyError, IndexError, TypeError):
                self.last_update_indexer = 0

            self.dirty = False
            return True

    def apply_tba_indexer_packet(self, packet: dict) -> list:
        """
        Apply metadata from a V4-mapped TVDB episode dict after a TBA name upgrade.

        Sets name and related fields present on the same packet (description, airdate,
        absolute_number, indexerid, last_update_indexer). Does not change status or delete.

        :param packet: Mapped episode dict (episodeName / firstAired / lastUpdated keys)
        :return: List of field names that changed
        """
        if not isinstance(packet, dict):
            return []

        new_name = (packet.get("episodeName") or "").strip()
        if not new_name or new_name == "TBA":
            return []

        if self.name != "TBA":
            return []

        changed = []
        old_name = self.name
        self.name = new_name
        if self.name != old_name:
            changed.append("name")

        overview = packet.get("overview")
        if overview is not None:
            overview = str(overview).strip()
            if overview and overview != self.description:
                self.description = overview
                changed.append("description")

        first_aired = packet.get("firstAired")
        if first_aired and first_aired != "0000-00-00":
            try:
                raw_airdate = [int(x) for x in str(first_aired).split("-")]
                new_airdate = datetime.date(raw_airdate[0], raw_airdate[1], raw_airdate[2])
                if new_airdate != self.airdate:
                    self.airdate = new_airdate
                    changed.append("airdate")
            except (ValueError, IndexError, TypeError):
                logger.debug(f"Ignoring unparseable firstAired {first_aired!r} for {self.show.name} {episode_num(self.season, self.episode)} during TBA update")

        if packet.get("absoluteNumber") not in (None, ""):
            new_absolute = try_int(packet.get("absoluteNumber"), None)
            if new_absolute is not None and new_absolute != self.absolute_number:
                self.absolute_number = new_absolute
                changed.append("absolute_number")

        if packet.get("id"):
            try:
                new_indexerid = int(packet.get("id"))
            except (TypeError, ValueError):
                new_indexerid = 0
            if new_indexerid and new_indexerid != self.indexerid:
                self.indexerid = new_indexerid
                changed.append("indexerid")

        remote_lu = try_int(packet.get("lastUpdated"), 0)
        if remote_lu and remote_lu != int(self.last_update_indexer or 0):
            self.last_update_indexer = remote_lu
            changed.append("last_update_indexer")

        return changed

    def _promote_aired_unaired_status(self, force_all: bool = False) -> bool:
        """Move UNAIRED/UNKNOWN to Skipped or the show default once the airdate is past.

        Other statuses are left alone, including Wanted, Skipped, and anything with a file.
        A future airdate or a missing airdate stays UNAIRED. ``force_all`` matches
        ``load_from_indexer``: it skips the SHOW_SKIP_OLDER window and uses the show default.

        :return: True when status changed
        """
        old_status = getattr(self, "status", None)
        if old_status not in (UNAIRED, UNKNOWN):
            return False

        airdate = getattr(self, "airdate", None)
        if not isinstance(airdate, datetime.date) or airdate >= sc_today() or airdate <= datetime.date.min:
            return False

        location = self.location if isinstance(getattr(self, "location", None), str) else ""
        if location and os.path.isfile(location):
            return False

        show = getattr(self, "show", None)
        show_location = getattr(show, "get_location", "") if show is not None else ""
        if (
            isinstance(show_location, str)
            and show_location
            and not os.path.isdir(show_location)
            and not settings.CREATE_MISSING_SHOW_DIRS
            and not settings.ADD_SHOWS_WO_DIR
        ):
            return False

        if getattr(self, "season", None) == 0:
            self.status = SKIPPED
            logger.debug(f"Episode is a Special, marking: {statusStrings[self.status]}")
        elif settings.SHOW_SKIP_OLDER > 0 and not force_all:
            # Only UNAIRED/UNKNOWN reach here. Older than the window becomes Skipped
            # even when the show default is Wanted. A force load skips this window.
            if airdate < sc_today() - datetime.timedelta(days=settings.SHOW_SKIP_OLDER):
                self.status = SKIPPED
                logger.debug(f"Episode air date is older than settings, marking: {statusStrings[self.status]}")
            else:
                self.status = self.show.default_ep_status
                logger.debug(f"Episode air date is newer than settings, marking: {statusStrings[self.status]}")
        else:
            self.status = self.show.default_ep_status
            logger.debug(f"Episode has already aired, marking: {statusStrings[self.status]}")

        return self.status != old_status

    def load_from_indexer(self, season=None, episode=None, force_all: bool = False, indexer_episode=None):
        """
        Load episode metadata from the indexer.

        :param indexer_episode: Optional pre-fetched episode dict (avoids a second HTTP call during bulk load).
        :return: True if applied (or skipped as unchanged), False on hard failure.
        """
        if indexer_episode is None:
            indexer_episode = self.idxr.episode(self.show, season or self.season, episode or self.episode)
        if not indexer_episode:
            if self.name:
                logger.debug("{} timed out, but we have enough info from other sources, allowing the error".format(self.indexer_name))
                return

            logger.error("{} timed out, unable to create the episode".format(self.indexer_name))
            return False

        # Skip no-op rewrites when TVDB lastUpdated has not advanced (Phase 2 call reduction)
        remote_last_updated = try_int(indexer_episode.get("lastUpdated"), 0)
        if not force_all and remote_last_updated and self.last_update_indexer and remote_last_updated <= int(self.last_update_indexer or 0):
            logger.debug(
                "{id}: Skipping indexer apply for {ep}; lastUpdated {remote} <= stored {local}".format(
                    id=self.show.indexerid,
                    ep=episode_num(season or self.season, episode or self.episode),
                    remote=remote_last_updated,
                    local=self.last_update_indexer,
                )
            )
            # TVDB often does not bump lastUpdated when a day passes. Still promote an
            # aired UNAIRED/UNKNOWN episode, or it stays unaired until a force update.
            TVEpisode._promote_aired_unaired_status(self, force_all=False)
            return True

        if not indexer_episode.get("episodeName"):
            if self.name:
                logger.info(
                    "This episode {show} - {ep} has no name on {indexer}. Keeping the name: {title}".format(
                        show=self.show.name, ep=episode_num(season, episode), indexer=self.indexer_name, title=self.name
                    )
                )
            else:
                self.name = "TBA"
                logger.info(
                    "This episode {show} - {ep} has no name on {indexer}. Setting to TBA".format(
                        show=self.show.name, ep=episode_num(season, episode), indexer=self.indexer_name
                    )
                )
        else:
            self.name = indexer_episode.get("episodeName")

        if not indexer_episode.get("absoluteNumber"):
            logger.debug(
                "{id}: This episode {show} - {ep} has no absolute number on {indexer}".format(
                    id=self.show.indexerid, show=self.show.name, ep=episode_num(season, episode), indexer=self.indexer_name
                )
            )
        else:
            logger.debug(
                "{id}: The absolute number for {ep} is: {absolute} ".format(
                    id=self.show.indexerid, ep=episode_num(season or self.season, episode or self.episode), absolute=indexer_episode["absoluteNumber"]
                )
            )
            self.absolute_number = try_int(indexer_episode["absoluteNumber"])

        self.season = (season, self.season)[season is None]
        self.episode = (episode, self.episode)[season is None]

        sickchill.show.scene_numbering.xem_refresh(self.show.indexerid, self.show.indexer)

        self.scene_absolute_number = sickchill.show.scene_numbering.get_scene_absolute_numbering(self.show.indexerid, self.show.indexer, self.absolute_number)

        self.scene_season, self.scene_episode = sickchill.show.scene_numbering.get_scene_numbering(
            self.show.indexerid, self.show.indexer, self.season, self.episode
        )

        if indexer_episode.get("overview"):
            self.description = indexer_episode.get("overview")

        first_aired = indexer_episode.get("firstAired")
        if not first_aired or first_aired == "0000-00-00":
            if self.status in (WANTED, UNAIRED, UNKNOWN):
                # Allow changing the airdate of wanted/unaired/unknown in cases of postponed episodes
                first_aired = str(datetime.date.min)
            else:
                first_aired = str(self.airdate)

        raw_airdate = [int(x) for x in first_aired.split("-")]

        try:
            self.airdate = datetime.date(raw_airdate[0], raw_airdate[1], raw_airdate[2])
        except (ValueError, IndexError, TypeError):
            # Changed this to error because it should NEVER happen now
            logger.error(f"Malformed air date of {first_aired} retrieved from {self.indexer_name} for ({self.show.name} - {episode_num(season, episode)})")
            # if I'm incomplete on the indexer, but I once was complete then just delete myself from the DB for now
            if self.indexerid != -1:
                self.delete_episode()
            return False

        if indexer_episode.get("id"):
            self.indexerid = indexer_episode.get("id")

        if not self.indexerid:
            logger.error("Failed to retrieve ID from {indexer}".format(indexer=self.indexer_name))
            if self.indexerid != -1:
                self.delete_episode()
            return False

        if remote_last_updated:
            self.last_update_indexer = remote_last_updated
        elif not self.last_update_indexer:
            # No TVDB timestamp; stamp local apply time so future empty lastUpdated does not thrash
            self.last_update_indexer = int(time.time())

        if not os.path.isdir(self.show.get_location) and not settings.CREATE_MISSING_SHOW_DIRS and not settings.ADD_SHOWS_WO_DIR:
            logger.info(f"The show dir {self.show.get_location} is missing, not bothering to change the episode statuses since it'd probably be invalid")
            return

        if self.location:
            logger.debug(
                "{id}: Setting status for {ep} based on status {status} and location {location}".format(
                    id=self.show.indexerid, ep=episode_num(season, episode), status=statusStrings[self.status], location=self.location
                )
            )

        if not os.path.isfile(self.location):
            if self.airdate >= sc_today() or self.airdate <= datetime.date.min:
                logger.debug(f"{self.show.indexerid}: Episode airs in the future or has no airdate, marking it {statusStrings[UNAIRED]}")
                self.status = UNAIRED
            elif not TVEpisode._promote_aired_unaired_status(self, force_all=force_all) and self.status not in (UNAIRED, UNKNOWN):
                # Wanted, skipped, snatched, ignored, downloaded, and archived stay as they are.
                logger.debug(f"Not touching status [ {statusStrings[self.status]} ] It could be skipped/ignored/snatched/archived")

        elif is_media_file(self.location):
            # leave propers alone, you have to either post-process them or manually change them back
            if self.status not in Quality.SNATCHED_PROPER + Quality.DOWNLOADED + Quality.SNATCHED + Quality.ARCHIVED:
                logger.debug(f"5 Status changes from {self.status} to {Quality.statusFromName(self.location)}")
                self.status = Quality.statusFromName(self.location, anime=self.show.is_anime)

        # shouldn't get here probably
        else:
            logger.debug(f"6 Status changes from {self.status} to {UNKNOWN}")
            self.status = UNKNOWN

    def load_from_nfo(self, location):
        if not os.path.isdir(self.show.get_location):
            logger.info(f"{self.show.indexerid}: The show dir is missing, not bothering to try loading the episode NFO")
            return

        logger.debug(f"{self.show.indexerid}: Loading episode details from the NFO file associated with {location}")

        self.location = location

        if self.location != "":
            if self.status == UNKNOWN and is_media_file(self.location):
                logger.debug(f"7 Status changes from {self.status} to {Quality.statusFromName(self.location, anime=self.show.is_anime)}")
                self.status = Quality.statusFromName(self.location, anime=self.show.is_anime)

            nfo_file = replace_extension(self.location, "nfo")
            logger.debug(f"{self.show.indexerid}: Using NFO name {nfo_file}")

            if os.path.isfile(nfo_file):
                try:
                    show_xml = ElementTree.ElementTree(file=nfo_file)
                except (SyntaxError, ValueError) as error:
                    logger.error(f"Error loading the NFO, backing up the NFO and skipping for now: {error}")
                    try:
                        os.rename(nfo_file, f"{nfo_file}.old")
                    except OSError as error:
                        logger.error(f"Failed to rename your episode's NFO file - you need to delete it or fix it: {error}")
                    raise NoNFOException("Error in NFO format")

                for ep_details in show_xml.iter("episodedetails"):
                    if (
                        ep_details.findtext("season") is None
                        or int(ep_details.findtext("season")) != self.season
                        or ep_details.findtext("episode") is None
                        or int(ep_details.findtext("episode")) != self.episode
                    ):
                        ep_string = episode_num(self.season, self.episode)
                        other_string = episode_num(ep_details.findtext("season"), ep_details.findtext("episode"))
                        logger.debug(
                            f"{self.show.indexerid}: NFO has an <episodedetails> block for a different episode - wanted {ep_string} but got {other_string}"
                        )
                        continue

                    if ep_details.findtext("title") is None or ep_details.findtext("aired") is None:
                        raise NoNFOException("Error in NFO format (missing episode title or airdate)")

                    self.name = ep_details.findtext("title")
                    self.episode = int(ep_details.findtext("episode"))
                    self.season = int(ep_details.findtext("season"))

                    sickchill.show.scene_numbering.xem_refresh(self.show.indexerid, self.show.indexer)

                    self.scene_absolute_number = sickchill.show.scene_numbering.get_scene_absolute_numbering(
                        self.show.indexerid, self.show.indexer, self.absolute_number
                    )

                    self.scene_season, self.scene_episode = sickchill.show.scene_numbering.get_scene_numbering(
                        self.show.indexerid, self.show.indexer, self.season, self.episode
                    )

                    self.description = ep_details.findtext("plot")
                    if self.description is None:
                        self.description = ""

                    if ep_details.findtext("aired"):
                        raw_airdate = [int(x) for x in ep_details.findtext("aired").split("-")]
                        self.airdate = datetime.date(raw_airdate[0], raw_airdate[1], raw_airdate[2])

                    self.has_nfo = True
            else:
                self.has_nfo = False

            if os.path.isfile(replace_extension(nfo_file, "tbn")):
                self.has_tbn = True
            else:
                self.has_tbn = False

    def __str__(self):
        return "\n".join(
            [
                f"{self.show.name} - S{self.season}E{self.episode} - {self.name}",
                f"location: {self.location}",
                f"description: {self.description}",
                f"subtitles: {','.join(self.subtitles)}",
                f"subtitles_searchcount: {self.subtitles_searchcount}",
                f"subtitles_lastsearch: {self.subtitles_lastsearch}",
                f"airdate: {self.airdate.toordinal()} ({self.airdate})",
                f"hasnfo: {self.has_nfo}",
                f"hastbn: {self.has_tbn}",
                f"status: {self.status}",
            ]
        )

    def create_meta_files(self):
        if not os.path.isdir(self.show.get_location):
            logger.info(f"{self.show.indexerid}: The show dir is missing, not bothering to try to create metadata")
            return

        self.create_nfo()
        self.create_thumbnail()

        if self.check_for_meta_files():
            self.save_to_db()

    def create_nfo(self):
        result = False

        for cur_provider in settings.metadata_provider_dict.values():
            result = cur_provider.create_episode_metadata(self) or result
            result = cur_provider.update_episode_metadata(self) or result

        return result

    def create_thumbnail(self):
        result = False

        for cur_provider in settings.metadata_provider_dict.values():
            result = cur_provider.create_episode_thumb(self) or result

        return result

    def delete_episode(self):
        logger.debug(_("Deleting {show} {ep} from the DB").format(show=self.show.name, ep=episode_num(self.season, self.episode)))

        # remove myself from the show dictionary
        if self.show.get_episode(self.season, self.episode, nfo_create=True) == self:
            logger.debug(_("Removing myself from my show's list"))
            del self.show.episodes[self.season][self.episode]

        # delete myself from the DB
        logger.debug(_("Deleting myself from the database"))
        main_db_con = db.DBConnection()
        main_db_con.action("DELETE FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?", [self.show.indexerid, self.season, self.episode])
        raise EpisodeDeletedException()

    def get_sql(self, existing_row=None):
        """
        Creates SQL queue for this episode if any of its data has been changed since the last save.

        :param existing_row: Row with episode_id and subtitles from a bulk read. ``False`` means the
            row is known to be absent. ``None`` selects it here.

        forceSave: If True it will create SQL queue even if no data has been changed since the
                    last save (aka if the record is not dirty).
        """
        try:
            if not self.dirty:
                logger.debug(f"{self.show.indexerid}: Not creating SQL queue - record is not dirty")
                return

            if existing_row is None:
                main_db_con = db.DBConnection()
                rows = main_db_con.select(
                    "SELECT episode_id, subtitles FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?",
                    [self.show.indexerid, self.season, self.episode],
                )
            elif existing_row is False:
                rows = []
            else:
                rows = [existing_row]

            ep_id = None
            if rows:
                ep_id = int(rows[0]["episode_id"])

            if ep_id:
                # use a custom update method to get the data into the DB for existing records.
                # Multi or added subtitle or removed subtitles
                if settings.SUBTITLES_MULTI or not rows[0]["subtitles"] or not self.subtitles:
                    return [
                        (
                            "UPDATE tv_episodes SET indexerid = ?, indexer = ?, name = ?, description = ?, subtitles = ?, "
                            "subtitles_searchcount = ?, subtitles_lastsearch = ?, airdate = ?, hasnfo = ?, hastbn = ?, status = ?, "
                            "location = ?, file_size = ?, release_name = ?, is_proper = ?, showid = ?, season = ?, episode = ?, "
                            "absolute_number = ?, version = ?, release_group = ?, last_update_indexer = ? WHERE episode_id = ?"
                        ),
                        [
                            self.indexerid,
                            self.indexer,
                            self.name,
                            self.description,
                            ",".join(self.subtitles),
                            self.subtitles_searchcount,
                            self.subtitles_lastsearch,
                            self.airdate.toordinal(),
                            self.has_nfo,
                            self.has_tbn,
                            self.status,
                            self.location,
                            self.file_size,
                            self.release_name,
                            self.is_proper,
                            self.show.indexerid,
                            self.season,
                            self.episode,
                            self.absolute_number,
                            self.version,
                            self.release_group,
                            int(self.last_update_indexer or 0),
                            ep_id,
                        ],
                    ]

                # Don't update the subtitle language when the srt file doesn't contain the alpha2 code, keep value from subliminal
                return [
                    (
                        "UPDATE tv_episodes SET indexerid = ?, indexer = ?, name = ?, description = ?, "
                        "subtitles_searchcount = ?, subtitles_lastsearch = ?, airdate = ?, hasnfo = ?, hastbn = ?, status = ?, "
                        "location = ?, file_size = ?, release_name = ?, is_proper = ?, showid = ?, season = ?, episode = ?, "
                        "absolute_number = ?, version = ?, release_group = ?, last_update_indexer = ? WHERE episode_id = ?"
                    ),
                    [
                        self.indexerid,
                        self.indexer,
                        self.name,
                        self.description,
                        self.subtitles_searchcount,
                        self.subtitles_lastsearch,
                        self.airdate.toordinal(),
                        self.has_nfo,
                        self.has_tbn,
                        self.status,
                        self.location,
                        self.file_size,
                        self.release_name,
                        self.is_proper,
                        self.show.indexerid,
                        self.season,
                        self.episode,
                        self.absolute_number,
                        self.version,
                        self.release_group,
                        int(self.last_update_indexer or 0),
                        ep_id,
                    ],
                ]
            else:
                # use a custom insert method to get the data into the DB.
                return [
                    (
                        "INSERT OR IGNORE INTO tv_episodes (episode_id, indexerid, indexer, name, description, subtitles, "
                        "subtitles_searchcount, subtitles_lastsearch, airdate, hasnfo, hastbn, status, location, file_size, "
                        "release_name, is_proper, showid, season, episode, absolute_number, version, release_group, last_update_indexer) VALUES "
                        "((SELECT episode_id FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?)"
                        ",?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?);"
                    ),
                    [
                        self.show.indexerid,
                        self.season,
                        self.episode,
                        self.indexerid,
                        self.indexer,
                        self.name,
                        self.description,
                        ",".join(self.subtitles),
                        self.subtitles_searchcount,
                        self.subtitles_lastsearch,
                        self.airdate.toordinal(),
                        self.has_nfo,
                        self.has_tbn,
                        self.status,
                        self.location,
                        self.file_size,
                        self.release_name,
                        self.is_proper,
                        self.show.indexerid,
                        self.season,
                        self.episode,
                        self.absolute_number,
                        self.version,
                        self.release_group,
                        int(self.last_update_indexer or 0),
                    ],
                ]
        except OperationalError as error:
            logger.error(f"Error while updating database: {error}")

    def save_to_db(self):
        """
        Saves this episode to the database if any of its data has been changed since the last save.

        forceSave: If True it will save to the database even if no data has been changed since the
                    last save (aka if the record is not dirty).
        """

        if not self.dirty:
            return

        new_value_dict = {
            "indexerid": self.indexerid,
            "indexer": self.indexer,
            "name": self.name,
            "description": self.description,
            "subtitles": ",".join(self.subtitles),
            "subtitles_searchcount": self.subtitles_searchcount,
            "subtitles_lastsearch": self.subtitles_lastsearch,
            "airdate": self.airdate.toordinal(),
            "hasnfo": self.has_nfo,
            "hastbn": self.has_tbn,
            "status": self.status,
            "location": self.location,
            "file_size": self.file_size,
            "release_name": self.release_name,
            "is_proper": self.is_proper,
            "absolute_number": self.absolute_number,
            "version": self.version,
            "release_group": self.release_group,
            "last_update_indexer": int(self.last_update_indexer or 0),
        }

        control_value_dict = {"showid": self.show.indexerid, "season": self.season, "episode": self.episode}

        logger.debug(f"{self.show.indexerid}: Saving episode details to database S{self.season}E{self.episode}: {statusStrings[self.status]}")

        # use a custom update/insert method to get the data into the DB
        main_db_con = db.DBConnection()
        main_db_con.upsert("tv_episodes", new_value_dict, control_value_dict)

    def full_path(self):
        if self.location is None or self.location == "":
            return None

        return os.path.join(self.show.location, self.location)

    def create_strings(self, pattern=None):
        patterns = ["%S.N.S%SE%0E", "%S.N.S%0SE%E", "%S.N.S%SE%E", "%S.N.S%0SE%0E", "%SN S%SE%0E", "%SN S%0SE%E", "%SN S%SE%E", "%SN S%0SE%0E"]

        strings = []
        if not pattern:
            for p in patterns:
                strings += [self.naming_pattern(p)]
            return strings
        return self.naming_pattern(pattern)

    @property
    def pretty_name(self):
        """
        Returns the name of this episode in a "pretty" human-readable format. Used for logging
        and notifications and such.

        Returns: A string representing the episode's name and season/ep numbers
        """

        if uses_absolute_numbering(self.show) and not self.show.scene:
            return self.naming_pattern("%SN - %AB - %EN")
        elif self.show.air_by_date:
            return self.naming_pattern("%SN - %AD - %EN")

        return self.naming_pattern("%SN - S%0SE%0E - %EN")

    def _ep_name(self):
        """
        Returns the name of the episode to use during renaming. Combines the names of related episodes.
        E.g. "Ep Name (1)" and "Ep Name (2)" becomes "Ep Name"
            "Ep Name" and "Other Ep Name" becomes "Ep Name & Other Ep Name"
        """

        multi_name_regex = r"(.*) \(\d{1,2}\)"

        self.related_episodes = sorted(self.related_episodes, key=lambda x: x.episode)

        if not self.related_episodes:
            good_name = self.name
        else:
            single_name = True
            current_good_name = None

            for current_name in [self.name] + [x.name for x in self.related_episodes]:
                match = re.match(multi_name_regex, current_name)
                if not match:
                    single_name = False
                    break

                if current_good_name is None:
                    current_good_name = match.group(1)
                elif current_good_name != match.group(1):
                    single_name = False
                    break

            if single_name:
                good_name = current_good_name
            else:
                good_name = self.name
                for related_episode in self.related_episodes:
                    good_name += f" & {related_episode.name}"

        return good_name

    def replace_map(self, pattern=None):
        """
        Generates a replacement map for this episode which maps all possible custom naming patterns to the correct
        value for this episode.

        Returns: A dict with patterns as the keys and their replacement values as the values.
        """

        ep_name = self._ep_name()

        def dot(name):
            # assert isinstance(name, unicode), f'{name} is not unicode'
            # re.sub str . was any char (messy) and sanitizer wouldn't allow brackets to remain without other issues.
            swap_chars = " -_"
            for x in swap_chars:
                name = name.replace(x, ".")
            return name

        def us(name):
            return re.sub("[ -]", "_", name)

        def release_name(name):
            if name:
                name = helpers.remove_non_release_groups(remove_extension(name))
            return name

        def release_group(show, name):
            if name:
                name = helpers.remove_non_release_groups(remove_extension(name))
            else:
                return ""

            try:
                parse_result = NameParser(name, show_object=show, naming_pattern=True).parse(name)
            except (InvalidNameException, InvalidShowException) as error:
                logger.debug(f"Unable to get parse release_group: {error}")
                return ""

            if not parse_result.release_group:
                return ""

            return parse_result.release_group.strip(".- []{}")

        episode_status_, episode_quality = Quality.splitCompositeStatus(self.status)

        # set the different show name variables and only 4 digit years
        show_name = self.show.name
        show_name_no_year = re.sub(r"\(\d{4}\)$", "", show_name).strip()
        # if the start year is less than 1 character there isn't one so revert to show name (safety check)
        if self.startyear:
            show_start_year = f"{show_name_no_year} ({self.startyear})"
        else:
            show_start_year = show_name

        if settings.NAMING_STRIP_YEAR:
            show_name = show_name_no_year
        else:
            show_name = self.show.name

        # remove brackets from both name sets
        if settings.NAMING_NO_BRACKETS:
            show_name = re.sub(r"[()]", "", show_name).strip()
            show_start_year = re.sub(r"[()]", "", show_start_year).strip()

        # try to get the release group
        release_grp = {"SICKCHILL": "SICKCHILL"}
        if hasattr(self, "location"):  # from the location name
            release_grp["location"] = release_group(self.show, self.location)
            if not release_grp["location"]:
                del release_grp["location"]
        stored_release_group = (self.release_group or "").strip(".- []{}")
        if stored_release_group:
            release_grp["database"] = stored_release_group
        if hasattr(self, "release_name"):
            release_grp["release_name"] = release_group(self.show, self.release_name)
            if not release_grp["release_name"]:
                del release_grp["release_name"]

        # use release_group, release_name, location in that order
        if "database" in release_grp:
            relgrp = "database"
        elif "release_name" in release_grp:
            relgrp = "release_name"
        elif "location" in release_grp:
            relgrp = "location"
        else:
            relgrp = "SICKCHILL"

        # Scene Quality (%SQN) encoder: prefer libmediainfo from the real file, else the release name.
        name_for_codec = (self.release_name or "").replace(release_grp[relgrp], "")
        uses_scene_quality = bool(pattern and re.search(r"%SQ([._]?N)", pattern, flags=re.IGNORECASE))
        if uses_scene_quality and not getattr(self, "is_naming_sample", False):
            media_file = getattr(self, "_naming_media_file", None) or self.location
            encoder = Quality.sceneQualityFromFile(media_file, episode_quality, name_for_codec)
        else:
            encoder = Quality.sceneQualityFromName(name_for_codec, episode_quality)
        if encoder and not getattr(self, "is_naming_sample", False):
            logger.debug(f"Found codec for '{show_name}: {ep_name}'.")

        return {
            "%SN": show_name,
            "%S.N": dot(show_name),
            "%S_N": us(show_name),
            "%SNY": show_start_year,
            "%S.N.Y": dot(show_start_year),
            "%S_N_Y": us(show_start_year),
            "%EN": ep_name,
            "%E.N": dot(ep_name),
            "%E_N": us(ep_name),
            "%QN": Quality.qualityStrings[episode_quality],
            "%Q.N": dot(Quality.qualityStrings[episode_quality]),
            "%Q_N": us(Quality.qualityStrings[episode_quality]),
            "%SQN": Quality.sceneQualityStrings[episode_quality] + encoder,
            "%SQ.N": dot(Quality.sceneQualityStrings[episode_quality] + encoder),
            "%SQ_N": us(Quality.sceneQualityStrings[episode_quality] + encoder),
            "%S": "" if self.season is None else str(self.season),
            "%0S": "" if self.season is None else f"{self.season:02d}",
            "%E": "" if self.episode is None else str(self.episode),
            "%0E": "" if self.episode is None else f"{self.episode:02d}",
            "%XS": "" if self.scene_season is None else str(self.scene_season),
            "%0XS": "" if self.scene_season is None else f"{self.scene_season:02d}",
            "%XE": "" if self.scene_episode is None else str(self.scene_episode),
            "%0XE": "" if self.scene_episode is None else f"{self.scene_episode:02d}",
            "%AB": "" if self.absolute_number is None else f"{self.absolute_number:03d}",
            "%XAB": "" if self.scene_absolute_number is None else f"{self.scene_absolute_number:03d}",
            "%RN": release_name(self.release_name),
            "%RG": release_grp[relgrp],
            "%CRG": release_grp[relgrp].upper(),
            "%AD": str(self.airdate or "").replace("-", " ") if self.airdate else "",
            "%A.D": str(self.airdate).replace("-", ".") if self.airdate else "",
            "%A_D": us(str(self.airdate)) if self.airdate else "",
            "%A-D": str(self.airdate) if self.airdate else "",
            "%Y": str(self.airdate.year) if self.airdate else "",
            "%M": str(self.airdate.month) if self.airdate else "",
            "%D": str(self.airdate.day) if self.airdate else "",
            "%CY": str(sc_today().year) if self.airdate else "",
            "%CM": str(sc_today().month) if self.airdate else "",
            "%CD": str(sc_today().day) if self.airdate else "",
            "%0M": f"{int(self.airdate.month):02d}" if self.airdate else "",
            "%0D": f"{int(self.airdate.day):02d}" if self.airdate else "",
            "%RT": "PROPER" if self.is_proper else "",
        }

    @staticmethod
    def format_string(pattern, replace_map):
        """
        Replaces all template strings with the correct value
        """

        result_name = pattern

        # do the replacements
        for cur_replacement in sorted(replace_map, reverse=True):
            result_name = result_name.replace(cur_replacement, sanitize_filename(replace_map[cur_replacement]))
            result_name = result_name.replace(cur_replacement.lower(), sanitize_filename(replace_map[cur_replacement].lower()))

        return result_name

    def naming_pattern(self, pattern=None, multi=None, anime_type=None):
        """
        Manipulates an episode naming pattern and then fills the template in
        """

        if pattern is None:
            pattern = settings.NAMING_PATTERN

        if multi is None:
            multi = settings.NAMING_MULTI_EP

        if settings.NAMING_CUSTOM_ANIME:
            if anime_type is None:
                anime_type = settings.NAMING_ANIME
        else:
            anime_type = 3

        replace_map = self.replace_map(pattern)

        result_name = pattern

        # Fallback for %RG only; pretty_name() must not persist a group parsed from location.
        if replace_map["%RG"] and replace_map["%RG"] != "SICKCHILL" and not (self.release_group or "").strip():
            logger.debug(f"Episode has no release group, replacing it with '{replace_map['%RG']}'")

        # if there's no release name then replace it with a reasonable facsimile
        if not replace_map["%RN"]:
            if self.show.air_by_date or self.show.sports:
                result_name = result_name.replace("%RN", "%S.N.%A.D.%E.N-" + replace_map["%RG"])
                result_name = result_name.replace("%rn", "%s.n.%A.D.%e.n-" + replace_map["%RG"].lower())

            elif anime_type != 3:
                result_name = result_name.replace("%RN", "%S.N.%AB.%E.N-" + replace_map["%RG"])
                result_name = result_name.replace("%rn", "%s.n.%ab.%e.n-" + replace_map["%RG"].lower())

            else:
                result_name = result_name.replace("%RN", "%S.N.S%0SE%0E.%E.N-" + replace_map["%RG"])
                result_name = result_name.replace("%rn", "%s.n.s%0se%0e.%e.n-" + replace_map["%RG"].lower())

            logger.debug(f"Episode has no release name, replacing it with a generic one: {result_name}")

        if not replace_map["%RT"]:
            result_name = re.sub("([ _.-]*)%RT([ _.-]*)", r"\2", result_name)

        # split off ep name part only
        name_groups = re.split(r"[\\/]", result_name)

        # figure out the double-ep numbering style for each group, if applicable
        for cur_name_group in name_groups:
            season_ep_regex = r"""
                                (?P<pre_sep>[ _.-]*)
                                ((?:s(?:eason|eries)?\s*)?%0?S(?![._]?N))
                                (.*?)
                                (%0?E(?![._]?N))
                                (?P<post_sep>[ _.-]*)
                              """
            ep_only_regex = r"(E?%0?E(?![._]?N))"

            # try the normal way
            season_ep_match = re.search(season_ep_regex, cur_name_group, re.IGNORECASE | re.VERBOSE)
            ep_only_match = re.search(ep_only_regex, cur_name_group, re.IGNORECASE | re.VERBOSE)

            # if we have a season and episode then collect the necessary data
            if season_ep_match:
                season_format = season_ep_match.group(2)
                ep_sep = season_ep_match.group(3)
                ep_format = season_ep_match.group(4)
                sep = season_ep_match.group("pre_sep")
                if not sep:
                    sep = season_ep_match.group("post_sep")
                if not sep:
                    sep = " "

                # force 2-3-4 format if they chose to extend
                if multi in (NAMING_EXTEND, NAMING_LIMITED_EXTEND, NAMING_LIMITED_EXTEND_E_PREFIXED):
                    ep_sep = "-"

                regex_used = season_ep_regex

            # if there's no season then there's not much choice, so we'll just force them to use 03-04-05 style
            elif ep_only_match:
                season_format = ""
                ep_sep = "-"
                ep_format = ep_only_match.group(1)
                sep = ""
                regex_used = ep_only_regex

            else:
                continue

            # we need at least this much info to continue
            if not ep_sep or not ep_format:
                continue

            # start with the ep string, e.g. E03
            ep_string = self.format_string(ep_format.upper(), replace_map)
            for other_ep in self.related_episodes:
                # for limited extend we only append the last ep
                if multi in (NAMING_LIMITED_EXTEND, NAMING_LIMITED_EXTEND_E_PREFIXED) and other_ep != self.related_episodes[-1]:
                    continue

                if multi == NAMING_DUPLICATE:
                    # add " - S01"
                    ep_string += sep + season_format

                elif multi == NAMING_SEPARATED_REPEAT:
                    ep_string += sep

                # add "E04"
                ep_string += ep_sep

                if multi == NAMING_LIMITED_EXTEND_E_PREFIXED:
                    ep_string += "E"

                ep_string += other_ep.format_string(ep_format.upper(), other_ep.replace_map())

            if anime_type != 3:
                if self.absolute_number == 0:
                    current_absolute_number = self.episode
                else:
                    current_absolute_number = self.absolute_number

                if self.season != 0:  # don't set absolute numbers if we are on specials !
                    if anime_type == 1:  # this crazy person wants both ! (note: +=)
                        ep_string += f"{sep}{current_absolute_number:03d}"
                    elif anime_type == 2:  # total anime freak only need the absolute number ! (note: =)
                        ep_string = f"{current_absolute_number:03d}"

                    for relEp in self.related_episodes:
                        if relEp.absolute_number != 0:
                            ep_string += f"-{relEp.absolute_number:03d}"
                        else:
                            ep_string += f"-{relEp.episode:03d}"

            regex_replacement = None
            if anime_type == 2 and not ep_only_match:
                regex_replacement = rf"\g<pre_sep>{ep_string}\g<post_sep>"
            elif season_ep_match:
                regex_replacement = rf"\g<pre_sep>\g<2>\g<3>{ep_string}\g<post_sep>"
            elif ep_only_match:
                regex_replacement = ep_string

            if regex_replacement:
                # fill out the template for this piece and then insert this piece into the actual pattern
                cur_name_group_result = re.sub("(?i)(?x)" + regex_used, regex_replacement, cur_name_group)
                result_name = result_name.replace(cur_name_group, cur_name_group_result)

        result_name = self.format_string(result_name, replace_map)

        if not getattr(self, "is_naming_sample", False):
            logger.debug(f"formatting pattern: {pattern} -> {result_name}")

        return result_name

    def proper_path(self):
        """
        Figures out the path where this episode SHOULD live according to the renaming rules, relative from the show dir
        """

        anime_type = settings.NAMING_ANIME
        if not self.show.is_anime:
            anime_type = 3

        result = self.formatted_filename(anime_type=anime_type)

        # if they want us to flatten it, and we're allowed to flatten it then we will
        if not (self.show.season_folders or settings.NAMING_FORCE_FOLDERS):
            return result

        # if not we append the folder on and use that

        result = os.path.join(self.formatted_dir(anime_type=anime_type), result)

        return result

    def formatted_dir(self, pattern=None, multi=None, anime_type=None):
        """
        Just the folder name of the episode
        """

        if pattern is None:
            # we only use ABD if it's enabled, this is an ABD show, AND this is not a multi-ep
            if self.show.air_by_date and settings.NAMING_CUSTOM_ABD and not self.related_episodes:
                pattern = settings.NAMING_ABD_PATTERN
            elif self.show.sports and settings.NAMING_CUSTOM_SPORTS and not self.related_episodes:
                pattern = settings.NAMING_SPORTS_PATTERN
            elif self.show.anime and settings.NAMING_CUSTOM_ANIME:
                pattern = settings.NAMING_ANIME_PATTERN
            else:
                pattern = settings.NAMING_PATTERN

        # split off the dirs only, if they exist
        name_groups = re.split(r"[\\/]", pattern)

        if len(name_groups) == 1:
            return ""

        return self.naming_pattern(os.sep.join(name_groups[:-1]), multi, anime_type)

    def formatted_filename(self, pattern=None, multi=None, anime_type=None):
        """
        Just the filename of the episode, formatted based on the naming settings
        """

        if pattern is None:
            # we only use ABD if it's enabled, this is an ABD show, AND this is not a multi-ep
            if self.show.air_by_date and settings.NAMING_CUSTOM_ABD and not self.related_episodes:
                pattern = settings.NAMING_ABD_PATTERN
            elif self.show.sports and settings.NAMING_CUSTOM_SPORTS and not self.related_episodes:
                pattern = settings.NAMING_SPORTS_PATTERN
            elif self.show.anime and settings.NAMING_CUSTOM_ANIME:
                pattern = settings.NAMING_ANIME_PATTERN
            else:
                pattern = settings.NAMING_PATTERN

        # split off the dirs only, if they exist
        name_groups = re.split(r"[\\/]", pattern)

        return sanitize_filename(self.naming_pattern(name_groups[-1], multi, anime_type))

    def rename(self):
        """
        Renames an episode file and all related files to the location and filename as specified
        in the naming settings.
        """

        if not os.path.isfile(self.location):
            logger.warning(f"Can't perform rename on {self.location} when it doesn't exist, skipping")
            return

        proper_path = self.proper_path()
        absolute_proper_path = os.path.join(self.show.location, proper_path)
        absolute_current_path_no_ext, file_ext = os.path.splitext(self.location)
        absolute_current_path_no_ext_length = len(absolute_current_path_no_ext)

        related_subs = []

        current_path = absolute_current_path_no_ext

        if absolute_current_path_no_ext.startswith(self.show.location):
            current_path = absolute_current_path_no_ext[len(self.show.location) :]

        logger.debug(f"Renaming/moving episode from the base path {self.location} to {absolute_proper_path}")

        # if it's already named correctly then don't do anything
        if proper_path == current_path:
            logger.debug(f"{self.indexerid}: File {self.location} is already named correctly, skipping")
            return

        # get related files
        related_files = postProcessor.PostProcessor(self.location).list_associated_files(self.location, subfolders=True, rename=True)

        # get related subs
        if self.show.subtitles and settings.SUBTITLES_DIR:
            # assume that the video file is in the subtitles dir to find associated subs
            subs_path = os.path.join(settings.SUBTITLES_DIR, os.path.basename(self.location))
            related_subs = postProcessor.PostProcessor(self.location).list_associated_files(subs_path, subtitles_only=True, subfolders=True, rename=True)

        logger.debug(f"Files associated to {self.location}: {related_files}")

        # move the ep file
        result = helpers.rename_ep_file(self.location, absolute_proper_path, absolute_current_path_no_ext_length)

        derived_release_group = ""
        if result and not (self.release_group or "").strip() and not (self.release_name or "").strip():
            candidate = (self.replace_map().get("%RG") or "").strip(".- []{}")
            if candidate and candidate != "SICKCHILL":
                derived_release_group = candidate

        # move related files
        for cur_related_file in related_files:
            # We need to fix something here because related files can be in subfolders and the original code doesn't handle this (at all)
            cur_related_dir = os.path.dirname(os.path.abspath(cur_related_file))
            subfolder = cur_related_dir.replace(os.path.dirname(os.path.abspath(self.location)), "")
            # We now have a subfolder. We need to add that to the absolute_proper_path.
            # First get the absolute proper-path dir
            proper_related_dir = os.path.dirname(os.path.abspath(absolute_proper_path + file_ext))
            proper_related_path = absolute_proper_path.replace(proper_related_dir, proper_related_dir + subfolder)

            cur_result = helpers.rename_ep_file(cur_related_file, proper_related_path, absolute_current_path_no_ext_length + len(subfolder))
            if not cur_result:
                logger.error(f"{self.indexerid}: Unable to rename file {cur_related_file}")

        for cur_related_sub in related_subs:
            absolute_proper_subs_path = os.path.join(settings.SUBTITLES_DIR, self.formatted_filename())
            cur_result = helpers.rename_ep_file(cur_related_sub, absolute_proper_subs_path, absolute_current_path_no_ext_length)
            if not cur_result:
                logger.error(f"{self.indexerid}: Unable to rename file {cur_related_sub}")

        # save the ep
        with self.lock:
            if result:
                self.location = absolute_proper_path + file_ext
                if derived_release_group:
                    self.release_group = derived_release_group
                for relEp in self.related_episodes:
                    relEp.location = absolute_proper_path + file_ext
                    if derived_release_group and not (relEp.release_group or "").strip() and not (relEp.release_name or "").strip():
                        relEp.release_group = derived_release_group

        # in case something changed with the metadata just do a quick check
        for curEp in [self] + self.related_episodes:
            curEp.check_for_meta_files()

        # save changes to the database
        sql_l = []
        with self.lock:
            for relEp in [self] + self.related_episodes:
                sql_l.append(relEp.get_sql())

        if sql_l:
            main_db_con = db.DBConnection()
            main_db_con.mass_action(sql_l)

    def airdate_modify_stamp(self):
        """
        Make the modify date and time of a file reflect the show air date and time.
        Note: Also called from postProcessor

        """
        if not all([settings.AIRDATE_EPISODES, self.airdate, self.location, self.show, self.show.airs, self.show.network]):
            return

        airdatetime = None

        try:
            airdate_ordinal = self.airdate.toordinal()
            if airdate_ordinal < 1:
                return

            airdatetime = network_timezones.parse_date_time(airdate_ordinal, self.show.airs, self.show.network)

            if settings.FILE_TIMESTAMP_TIMEZONE == "local":
                airdatetime = airdatetime.astimezone(network_timezones.sc_timezone)

            file_mtime = datetime.datetime.fromtimestamp(os.path.getmtime(self.location), tz=airdatetime.tzinfo)

            if file_mtime != airdatetime:
                # Get airdatetime, remove tm_isdst and set to -1 unknown for autofill by mktime
                airdatetime = time.struct_time(airdatetime.timetuple()[:8] + (-1,))
                logger.debug(
                    f"{self.show.indexerid}: About to modify date of '{self.location}' to show air date {time.strftime('%b %d,%Y (%H:%M)', airdatetime)}"
                )
                if helpers.touchFile(self.location, time.mktime(airdatetime)):
                    logger.info(
                        f"{self.show.indexerid}: Changed modify date of '{os.path.basename(self.location)}' to "
                        f"show air date {time.strftime('%b %d,%Y (%H:%M)', airdatetime)}"
                    )
                else:
                    logger.warning(
                        f"{self.show.indexerid}: Unable to modify date of '{os.path.basename(self.location)}' "
                        f"to show air date {time.strftime('%b %d,%Y (%H:%M)', airdatetime)}"
                    )

        except (OSError, OverflowError, ValueError) as error:
            logger.warning(
                f"{self.show.indexerid}: Failed to modify date of '{os.path.basename(self.location)}' to show "
                f"air date {time.strftime('%b %d,%Y (%H:%M)', airdatetime)}, raw air date time: {airdatetime}: {error}"
            )

    def cleanup_download_properties(self):
        """
        Clean the properties related with the current download.
        Use only when replacing with a new release or similar tasks.
        """
        self.file_size = 0
        self.is_proper = False
        self.location = ""
        self.release_group = ""
        self.release_name = ""
        self._location = ""
        self._release_group = ""

    def __getstate__(self):
        d = dict(self.__dict__)
        del d["lock"]
        return d

    def __setstate__(self, d):
        d["lock"] = threading.Lock()
        self.__dict__.update(d)
