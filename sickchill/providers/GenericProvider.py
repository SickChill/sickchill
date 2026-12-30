import copy
import re
import time
from base64 import b16encode, b32decode
from datetime import datetime
from email.utils import parsedate_to_datetime
from os.path import join
from random import shuffle
from typing import TYPE_CHECKING, Callable, ClassVar, Dict, Iterable, List, Union
from urllib.parse import urljoin

from requests.structures import CaseInsensitiveDict
from requests.utils import add_dict_to_cookiejar

import sickchill
from sickchill import logger
from sickchill.common import MULTI_EP_RESULT, SEASON_RESULT, Quality, uses_absolute_numbering
from sickchill.db import DBConnection
from sickchill.helper import filters
from sickchill.helper.common import is_blocked_search_result, sanitize_filename, valid_url
from sickchill.helper.helpers import download_file, getURL, make_session, remove_file_failed
from sickchill.helper.network_timezones import sc_timezone
from sickchill.process.name_parser.parser import InvalidNameException, InvalidShowException, NameParser
from sickchill.providers.result_classes import Proper, SearchResult
from sickchill.search.tvcache import TVCache
from sickchill.show.show_name_helpers import all_possible_show_names

if TYPE_CHECKING:
    from sickchill.tv import TVEpisode


# Pause after HTTP 429, then skip further requests for this provider until cooldown elapses.
_RATE_LIMIT_SLEEP_DEFAULT = 30
_RATE_LIMIT_SLEEP_MIN = 15
_RATE_LIMIT_COOLDOWN = 300


def _episode_is_special(episode) -> bool:
    """Season 0 is Specials. Integer 0 is valid, so do not use truthiness checks."""
    try:
        return int(getattr(episode, "season", None)) == 0
    except (TypeError, ValueError):
        return False


def _retry_after_seconds(value, default: int = _RATE_LIMIT_SLEEP_DEFAULT) -> int:
    """Parse Retry-After (seconds or HTTP-date); at least _RATE_LIMIT_SLEEP_MIN."""
    if value in (None, ""):
        seconds = default
    else:
        try:
            seconds = int(value)
        except (TypeError, ValueError):
            try:
                retry_at = parsedate_to_datetime(str(value))
                seconds = int(retry_at.timestamp() - time.time())
            except Exception:
                seconds = default
    return max(_RATE_LIMIT_SLEEP_MIN, seconds)


class GenericProvider(object):
    NZB = "nzb"
    NZBDATA = "nzbdata"
    TORRENT = "torrent"

    PROVIDER_BROKEN = 0
    PROVIDER_DAILY = 1
    PROVIDER_BACKLOG = 2
    PROVIDER_OK = 3

    ProviderStatus: ClassVar[dict] = {
        PROVIDER_BROKEN: _("Not working"),
        PROVIDER_DAILY: _("Daily/RSS only"),
        PROVIDER_BACKLOG: _("Backlog/Manual Search only"),
        PROVIDER_OK: _("Daily/RSS and Backlog/Manual Searches working"),
    }

    def __init__(self, name):
        self.__original_url = None
        self.__original_urls = None

        self.name = name

        self.anime_only = False
        self.bt_cache_urls = [
            # "http://torcache.net/torrent/{torrent_hash}.torrent",
            # "http://torrentproject.se/torrent/{torrent_hash}.torrent",
            # "http://thetorrent.org/torrent/{torrent_hash}.torrent",
            # "http://btdig.com/torrent/{torrent_hash}.torrent",
            ("https://torrage.info/download?h={torrent_hash}", "https://torrage.info/torrent.php?h={torrent_hash}"),
            "https://itorrents.org/torrent/{torrent_hash}.torrent?title={torrent_name}",
        ]
        self.cache = TVCache(self)

        self.current_episode_object = None

        self.enable_backlog = False
        self.enable_daily = False
        self.enabled = False
        self.headers = CaseInsensitiveDict()
        self.proper_strings = ["PROPER|REPACK|REAL"]
        self.provider_type = None
        self.public = False
        self.search_fallback = False
        self.search_mode = None
        self.session = make_session()
        self.show = None
        self.supports_absolute_numbering = False
        self.supports_backlog = True
        self.supports_movies = False

        self.url = ""
        self.urls = {}

        # Use and configure the attribute enable_cookies to show or hide the cookies input field per provider
        self.enable_cookies = False
        self.cookies = ""
        self.rss_cookies = ""

        self.ability_status = self.PROVIDER_OK

        self.size_units = ["B", "KB", "MB", "GB", "TB", "PB"]
        self._rate_limited_until = 0.0

        shuffle(self.bt_cache_urls)

    def is_rate_limited(self) -> bool:
        return time.time() < self._rate_limited_until

    def mark_rate_limited(self, retry_after=None) -> None:
        """Record a cooldown after HTTP 429 so further requests for this provider are skipped."""
        delay = _retry_after_seconds(retry_after)
        cooldown = max(delay, _RATE_LIMIT_COOLDOWN)
        first = not self.is_rate_limited()
        self._rate_limited_until = max(self._rate_limited_until, time.time() + cooldown)
        if not first:
            return
        logger.warning(f"{self.name}: HTTP 429 Too Many Requests; skipping further requests for {int(cooldown)}s")

    def download_result(self, result):
        if self.is_rate_limited():
            logger.debug(f"{self.name}: skipping download (rate limited)")
            return False

        if not self.login():
            return False

        urls, filename = self._make_url(result)

        for url in urls:
            if self.is_rate_limited():
                logger.debug(f"{self.name}: stopping download attempts (rate limited)")
                return False
            if "NO_DOWNLOAD_NAME" in url:
                continue

            if isinstance(url, tuple):
                referer = url[1]
                url = url[0]
            else:
                referer = "/".join(url.split("/")[:3]) + "/"

            if url.startswith("http"):
                self.headers.update({"Referer": referer})

            logger.info(f"Downloading a result from {self.name} at {url}")

            downloaded_filename = download_file(
                url, filename, session=self.session, headers=self.headers, hooks={"response": self.get_url_hook}, return_filename=True
            )
            if downloaded_filename:
                if self._verify_download(downloaded_filename):
                    logger.info(f"Saved result to {downloaded_filename}")
                    return True

                logger.warning(f"Could not download {url}")
                remove_file_failed(downloaded_filename)

        if urls:
            logger.warning(f"{self.name} : Failed to download any results")

        return False

    def find_propers(self, search_date=None):
        results = self.cache.list_propers(search_date)

        return [Proper(x["name"], x["url"], datetime.fromtimestamp(x["time"], tz=sc_timezone), self.show) for x in results]

    def proper_search_add_string(self) -> str:
        """Collapse proper_strings into one OR'd token for a single provider search."""
        parts: list[str] = []
        seen: set[str] = set()
        for item in self.proper_strings or ["PROPER|REPACK|REAL"]:
            for part in str(item).replace("{{", "").replace("}}", "").split("|"):
                part = part.strip(" .")
                key = part.upper()
                if part and key not in seen:
                    seen.add(key)
                    parts.append(part)
        if not parts:
            return "PROPER"
        if len(parts) == 1:
            return parts[0]
        return "|".join(parts)

    def find_search_results(self, show, episodes, search_mode, manual_search=False, download_current_quality=False):
        self._check_auth()
        self.show = show

        results = {}
        items_list = []
        searched_scene_season = None

        cached = self.cache.find_needed_episodes(episodes, manual_search, download_current_quality) if episodes else {}
        for episode in episodes:
            cache_result = cached.get(episode, [])
            if cache_result:
                if episode.episode not in results:
                    results[episode.episode] = cache_result
                else:
                    results[episode.episode].extend(cache_result)

            if search_mode == "season" and searched_scene_season == episode.scene_season:
                continue

            search_strings = []
            searched_scene_season = episode.scene_season

            # Live q= is title + Sxx/SxxExx only; quality is in provider categories and result filters.
            if search_mode == "season":
                search_strings = self.get_season_search_strings(episode)
            elif search_mode == "episode":
                search_strings = self.get_episode_search_strings(episode)

            self.current_episode_object = episode
            logger.debug(f"{self.name}: live {search_mode} search for {getattr(episode, 'pretty_name', episode)}")

            for search_string in search_strings:
                items_list += self.search(search_string)

        parsed_rows = []
        for item in items_list:
            title, url = self._get_title_and_url(item)
            if is_blocked_search_result(title, url):
                logger.info(f"Skipping result {title} because it is a .exe file")
                continue
            seeders, leechers = self._get_seeders_and_leechers(item)
            size = self._get_size(item)

            try:
                parse_result = NameParser(parse_method=("normal", "anime")[show.is_anime]).parse(title)
            except (InvalidNameException, InvalidShowException) as error:
                logger.debug(f"{error}")
                continue

            quality = parse_result.quality
            if quality == Quality.NONE:
                continue  # Skipping an HEVC when HEVC is not allowed by settings
            parsed_rows.append((quality, item, title, url, seeders, leechers, size, parse_result))

        unknown_rows = [row for row in parsed_rows if row[0] == Quality.UNKNOWN]
        known_rows = [row for row in parsed_rows if row[0] != Quality.UNKNOWN]
        known_rows.sort(key=lambda row: row[0], reverse=True)
        parsed_rows = known_rows + unknown_rows

        cache_list = []

        for quality, item, title, url, seeders, leechers, size, parse_result in parsed_rows:
            show_object = parse_result.show
            release_group = parse_result.release_group
            version = parse_result.version
            skip_release = False
            actual_episodes = []
            actual_season = -1

            date_show = bool(show_object.air_by_date or show_object.sports)
            searching_specials = search_mode == "episode" and bool(episodes) and all(_episode_is_special(ep) for ep in episodes)
            parsed_special = parse_result.season_number == 0 and bool(parse_result.episode_numbers)
            if not date_show or (searching_specials and parsed_special):
                if search_mode == "season":
                    if parse_result.episode_numbers:
                        logger.debug(f"This is supposed to be a season pack search but the result {title} is not a valid season pack, skipping it")
                        skip_release = True
                    elif not [ep for ep in episodes if parse_result.season_number == (ep.season, ep.scene_season)[ep.show.is_scene]]:
                        logger.info(f"This season result {title} is for a season we are not searching for, skipping it")
                        skip_release = True

                else:
                    if not all(
                        [
                            parse_result.season_number is not None,
                            parse_result.episode_numbers,
                            [ep for ep in episodes if ep.season == parse_result.season_number and ep.episode in parse_result.episode_numbers],
                        ]
                    ) and not all(
                        [
                            # fallback for anime on absolute numbering
                            parse_result.is_anime,
                            parse_result.ab_episode_numbers is not None,
                            [ep for ep in episodes if ep.show.is_anime and ep.absolute_number in parse_result.ab_episode_numbers],
                        ]
                    ):
                        logger.info(f"The result {title} doesn't seem to match an episode that we are currently trying to snatch, skipping it")
                        skip_release = True

                if not skip_release:
                    actual_season = parse_result.season_number
                    actual_episodes = parse_result.episode_numbers
            else:
                same_day_special = False

                if not parse_result.is_air_by_date:
                    logger.debug(f"This is supposed to be a date search but the result {title} didn't parse as one, skipping it")
                    skip_release = True
                else:
                    air_date = parse_result.air_date.toordinal()
                    db = DBConnection()
                    sql_results = db.select("SELECT season, episode FROM tv_episodes WHERE showid = ? AND airdate = ?", [show_object.indexerid, air_date])

                    if len(sql_results) == 2:
                        if int(sql_results[0]["season"]) == 0 and int(sql_results[1]["season"]) != 0:
                            actual_season = int(sql_results[1]["season"])
                            actual_episodes = [int(sql_results[1]["episode"])]
                            same_day_special = True
                        elif int(sql_results[1]["season"]) == 0 and int(sql_results[0]["season"]) != 0:
                            actual_season = int(sql_results[0]["season"])
                            actual_episodes = [int(sql_results[0]["episode"])]
                            same_day_special = True
                    elif len(sql_results) != 1:
                        logger.warning("Tried to look up the date for the episode {0} but the database didn't give proper results, skipping it".format(title))
                        skip_release = True

                    if not skip_release and not same_day_special:
                        actual_season = int(sql_results[0]["season"])
                        actual_episodes = [int(sql_results[0]["episode"])]

            logger.debug(f"Adding item from search to cache: {title}")

            cache_item = self.cache.add_cache_entry(title, url, size, seeders, leechers, parse_result=parse_result)

            if cache_item is not None:
                cache_list.append(cache_item)

            if skip_release:
                continue

            for episode_number in actual_episodes:
                if not show_object.want_episode(actual_season, episode_number, quality, manual_search, download_current_quality, release_name=title):
                    skip_release = True
                    break

            if skip_release:
                logger.debug(_("Ignoring result {title}.").format(title=title))
                continue

            logger.debug(_("Found result {title} at {url}.").format(title=title, url=url))

            episode_objects = []
            for current_episode in actual_episodes:
                episode_objects.append(show_object.get_episode(actual_season, current_episode))

            result = self.get_result(episode_objects, url)
            result.show = show_object
            result.name = title
            result.quality = quality
            result.release_group = release_group
            result.version = version
            result.content = None
            result.size = self._get_size(item)

            if len(episode_objects) == 1:
                episode_number = episode_objects[0].episode
                logger.debug("Single episode result.")
            elif len(episode_objects) > 1:
                episode_number = MULTI_EP_RESULT
                logger.debug(f"Separating multi-episode result to check for later - result contains episodes: {parse_result.episode_numbers}")
            elif len(episode_objects) == 0:
                episode_number = SEASON_RESULT
                logger.debug("Separating full season result to check for later")
            else:
                episode_number = None

            if episode_number not in results:
                results[episode_number] = [result]
            else:
                results[episode_number].append(result)

        if cache_list:
            # A live hit for a release already in the cache must stay selectable.
            # The cached copy can carry an older download URL for the same name.
            results = self._drop_stale_cached_urls(results, cache_list)
            # Access to a protected member of a client class
            cache_db = self.cache.get_db()
            cache_db.mass_upsert("results", cache_list, replace_same_release=True)

        return results

    @staticmethod
    def _drop_stale_cached_urls(results, cache_list):
        """Drop a cached URL when this search already has a fresh URL for that release."""
        fresh_urls = {}
        for values, _control in cache_list or []:
            fresh_urls.setdefault(values["name"], set()).add(values["url"])
        if not fresh_urls:
            return results

        # A multi-episode hit lives in another bucket from the cached first episode.
        covered = set()
        for found in results.values():
            for item in found:
                if item.name in fresh_urls and item.url in fresh_urls[item.name]:
                    covered.add(item.name)

        preferred = {}
        for episode_number, found in results.items():
            preferred[episode_number] = [item for item in found if item.name not in covered or item.url in fresh_urls.get(item.name, ())]
        return preferred

    def get_id(self, suffix=""):
        return GenericProvider.make_id(self.name) + str(suffix)

    @property
    def uses_configurable_categories(self) -> bool:
        """True for Newznab and Jackett-SC (user-editable category id lists).

        Torrent providers other than Jackett-SC reuse ``categories`` for hardcoded
        ints/lists/dicts or query strings and must not be overwritten with
        Newznab-style string defaults (#9148 TorrentDay regression).
        """
        return False

    def get_quality(self, item, anime=False):
        (title, url_) = self._get_title_and_url(item)
        quality = Quality.scene_quality(title, anime)

        return quality

    def get_result(self, episodes, url):
        return self._get_result(episodes, self, url)

    # noinspection PyUnusedLocal
    def get_url_hook(self, response, **kwargs_):
        if response:
            logger.debug(f"{response.request.method} URL: {response.request.url} [Status: {response.status_code}]")
            if getattr(response, "status_code", None) == 429:
                headers = getattr(response, "headers", None) or {}
                self.mark_rate_limited(headers.get("Retry-After") or headers.get("retry-after"))

            if response.request.method == "POST":
                logger.debug(f"With post data: {logger.redact_post_body(response.request.body)}")

    def get_url(self, url, post_data=None, params=None, timeout=30, **kwargs):
        if self.is_rate_limited():
            logger.debug(f"{self.name}: skipping URL request (rate limited)")
            return ""
        kwargs["hooks"] = {"response": self.get_url_hook}
        return getURL(url, post_data=post_data, params=params, headers=self.headers, timeout=timeout, session=self.session, **kwargs)

    def image_name(self):
        return self.get_id() + ".png"

    @property
    def is_active(self):
        return False

    @property
    def is_enabled(self):
        return bool(self.enabled)

    @property
    def daily_enabled(self):
        return int(self.enable_daily)

    @property
    def backlog_enabled(self):
        return int(self.enable_backlog)

    @property
    def search_fallback_enabled(self):
        return int(self.search_fallback)

    @property
    def can_daily(self):
        return self.ability_status & self.PROVIDER_DAILY != 0

    @property
    def can_backlog(self):
        return self.ability_status & self.PROVIDER_BACKLOG != 0 and self.supports_backlog

    def status(self):
        return self.ProviderStatus.get(self.ability_status)

    @staticmethod
    def make_id(name):
        if not name:
            return ""

        return re.sub(r"[^\w_]", "_", str(name).strip().lower())

    def search_rss(self, episodes):
        return self.cache.find_needed_episodes(episodes)

    def seed_ratio(self):
        return ""

    def _check_auth(self):
        return True

    def login(self):
        return True

    def search(self, strings):
        return []

    def _get_result(self, episodes, provider, url):
        return SearchResult(episodes, provider, url)

    def get_episode_search_strings(self, episode: "TVEpisode", add_string: str = "") -> Union[List[Dict], Iterable]:
        if not episode:
            return []

        search_string = {"Episode": set()}
        is_special = _episode_is_special(episode)

        for show_name in all_possible_show_names(episode.show, season=episode.scene_season):
            episode_string = show_name + " "
            episode_string_fallback = None

            # Specials are season 0 and search as S00Exx, including air-by-date and absolute-numbered shows.
            if not is_special and episode.show.air_by_date:
                episode_string += str(episode.airdate).replace("-", " ")
            elif not is_special and episode.show.sports:
                episode_string += str(episode.airdate).replace("-", " ")
                episode_string += ("|", " ")[len(self.proper_strings) > 1]
                episode_string += episode.airdate.strftime("%b")
            elif not is_special and uses_absolute_numbering(episode.show):
                episode_string_fallback = episode_string + "{0:02d}".format(int(episode.scene_absolute_number))
                episode_string += "{0:03d}".format(int(episode.scene_absolute_number))
            else:
                episode_string += sickchill.helper.config.naming_ep_type[2] % {
                    "seasonnumber": episode.scene_season,
                    "episodenumber": episode.scene_episode,
                }

            if add_string:
                episode_string += " " + add_string
                if episode_string_fallback:
                    episode_string_fallback += " " + add_string

            search_string["Episode"].add(episode_string.strip())
            if episode_string_fallback:
                search_string["Episode"].add(episode_string_fallback.strip())

        return [search_string]

    def get_season_search_strings(self, episode: "TVEpisode") -> List[Dict]:
        search_string = {"Season": set()}

        for show_name in all_possible_show_names(episode.show, season=episode.scene_season):
            season_string = show_name + " "

            if episode.show.air_by_date or episode.show.sports:
                season_string += str(episode.airdate).split("-")[0]
            elif uses_absolute_numbering(episode.show):
                # use string below if you really want to search on season with number
                # season_string += 'Season ' + '{0:d}'.format(int(episode.scene_season))
                season_string += "Season"  # ignore season number to get all seasons in all formats
            else:
                season_string += "S{0:02d}".format(int(episode.scene_season))

            search_string["Season"].add(season_string.strip())

        return [search_string]

    def _get_size(self, item):
        try:
            return item.get("size", -1)
        except AttributeError:
            return -1

    def _get_seeders_and_leechers(self, item):
        try:
            return item.get("seeders", -1), item.get("leechers", -1)
        except AttributeError:
            return -1, -1

    def _get_storage_dir(self):
        return ""

    def _get_title_and_url(self, item):
        if not item:
            return "", ""

        title = item.get("title", "")
        url = item.get("link", "")

        if title:
            title = "" + title.replace(" ", ".")
        else:
            title = ""

        if url:
            url = url.replace("&amp;", "&").replace("%26tr%3D", "&tr=")
        else:
            url = ""

        return title, url

    @staticmethod
    def hash_from_magnet(magnet):
        try:
            torrent_hash = re.findall(r"urn:btih:(\w{32,40})", magnet)[0].upper()
            if len(torrent_hash) == 32:
                torrent_hash = b16encode(b32decode(torrent_hash)).upper()
            return torrent_hash
        except Exception:
            logger.exception(f"Unable to extract torrent hash or name from magnet: {magnet}")
            return ""

    def _make_url(self, result):
        if not result:
            return "", ""

        filename = ""

        result.url = result.url.replace("http://itorrents.org", "https://itorrents.org")

        urls = [result.url]
        if result.url.startswith("magnet"):
            torrent_hash = self.hash_from_magnet(result.url)
            if not torrent_hash:
                return urls, filename

            try:
                torrent_name = re.findall("dn=([^&]+)", result.url)[0]
            except Exception:
                torrent_name = "NO_DOWNLOAD_NAME"

            urls = []
            for cache_url in self.bt_cache_urls:
                if isinstance(cache_url, tuple):
                    urls.append(
                        (
                            cache_url[0].format(torrent_hash=torrent_hash, torrent_name=torrent_name),
                            cache_url[1].format(torrent_hash=torrent_hash, torrent_name=torrent_name),
                        )
                    )
                else:
                    urls.append(cache_url.format(torrent_hash=torrent_hash, torrent_name=torrent_name))

        if "torrage.info/torrent.php" in result.url:
            torrent_hash = result.url.split("=")[1]
            urls = [
                (
                    "https://t.torrage.info/download?h={torrent_hash}".format(torrent_hash=torrent_hash),
                    "https://torrage.info/torrent.php?h={torrent_hash}".format(torrent_hash=torrent_hash),
                )
            ]

        filename = join(self._get_storage_dir(), sanitize_filename(result.name) + "." + self.provider_type)

        return urls, filename

    def _verify_download(self, filename):
        return True

    def add_cookies_from_ui(self):
        """
        Adds the cookies configured from UI to the providers requests session
        :return: A tuple with the result (success result, and a descriptive message in str)
        """

        # This is the generic attribute used to manually add cookies for provider authentication
        if self.enable_cookies and self.cookies:
            cookie_validator = re.compile(r"^(\w+=[\w%-]+)(;\w+=[\w%-]+)*$")
            if not cookie_validator.match(self.cookies):
                return False, f"Cookie is not correctly formatted: {self.cookies}"

            new_cookies = {}
            for cookie in self.cookies.split(";"):
                key, value = cookie.rsplit("=", 1)
                new_cookies[key] = value

            add_dict_to_cookiejar(self.session.cookies, new_cookies)
            return True, "torrent cookie"

        return False, f"No Cookies added from ui for provider: {self.name}"

    def check_set_option(self, view, option, default="", cast: Callable = str, unhide=False):
        if hasattr(self, option):
            if view.request.method == "GET":
                value = view.get_query_argument(self.get_id("_" + option), default=default)
            elif view.request.method == "POST":
                value = view.get_body_argument(self.get_id("_" + option), default=default)
            else:
                raise AttributeError("We currently only work with GET and POST requests")

            if unhide:
                value = filters.unhide(getattr(self, option), value)

            return setattr(self, option, cast(value))

    @classmethod
    def invalid_url(cls, url):
        return not valid_url(url)

    def __store_original_urls(self):
        if not self.__original_url:
            # make sure we keep a clean copy of the original base url, in case they reset the custom url
            self.__original_url = self.url

        if not self.__original_urls:
            # make sure we keep a clean copy of the original urls, in case they reset the custom url
            self.__original_urls = copy.deepcopy(self.urls)

    def __restore_original_urls(self):
        # custom_url removed/reset, set urls back to defaults
        if hasattr(self, "__original_urls"):
            self.urls = copy.deepcopy(self.__original_urls)
        if hasattr(self, "__original_url"):
            self.url = self.__original_url

    def check_and_update_urls(self):
        has_custom_url = False
        custom_url_valid = True
        if hasattr(self, "custom_url") and hasattr(self, "url") and hasattr(self, "urls"):
            has_custom_url = bool(self.custom_url)
            custom_url_valid = valid_url(self.custom_url)
            if has_custom_url and custom_url_valid:
                self.__store_original_urls()

                for url in self.__original_urls:
                    # update each url in our urls to have the correct proxy url
                    self.urls[url] = urljoin(self.custom_url, self.__original_urls[url].split(self.__original_url)[1])
            else:
                self.__restore_original_urls()

        return (True, custom_url_valid)[has_custom_url]
