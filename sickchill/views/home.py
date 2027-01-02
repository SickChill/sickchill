import ast
import base64
import binascii
import datetime
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote_plus

import requests
from markupsafe import Markup

import sickchill
from sickchill import adba, clients, db, logger, notifiers, settings
from sickchill.clients import sab
from sickchill.clients.trakt_api import (
    TraktAPI,
    traktDeviceCodeExpiredException,
    traktDeviceCodePendingException,
    traktException,
    traktRateLimitException,
)
from sickchill.common import (
    FAILED,
    IGNORED,
    SKIPPED,
    SNATCHED_BEST,
    UNAIRED,
    WANTED,
    Overview,
    Quality,
    parse_anime_form,
    parse_anime_mode,
    statusStrings,
)
from sickchill.helper import config, filters, helpers, network_timezones, scdatetime, try_int, ui
from sickchill.helper.common import episode_num, pretty_file_size
from sickchill.helper.exceptions import CantUpdateShowException, NoNFOException, ShowDirectoryNotFoundException
from sickchill.helper.network_timezones import sc_today
from sickchill.providers import result_classes
from sickchill.providers.GenericProvider import GenericProvider
from sickchill.providers.metadata.generic import GenericMetadata
from sickchill.providers.metadata.helpers import getShowImage, is_allowed_show_image_url
from sickchill.search import search_queue
from sickchill.show.blackandwhitelist import BlackAndWhiteList, short_group_names
from sickchill.show.scene_numbering import (
    get_scene_absolute_numbering,
    get_scene_absolute_numbering_for_show,
    get_scene_numbering,
    get_scene_numbering_for_show,
    get_xem_absolute_numbering_for_show,
    get_xem_numbering_for_show,
    set_scene_numbering,
)
from sickchill.show.Show import Show
from sickchill.system.Restart import Restart
from sickchill.system.Shutdown import Shutdown
from sickchill.update_manager import UpdateManager
from sickchill.views.common import PageTemplate
from sickchill.views.index import WebRoot
from sickchill.views.routes import Route

if TYPE_CHECKING:
    from sickchill.tv import TVShow


_SHOW_STATISTICS_TTL_SECONDS = 60
_show_statistics_lock = threading.Lock()
# stored_at, today ordinal, display specials, (show_stat, max_download_count)
_show_statistics_cache = [None, None, None, None]


def clear_show_statistics_cache() -> None:
    """Drop the cached home statistics. The next call reads the database again."""
    with _show_statistics_lock:
        _show_statistics_cache[:] = [None, None, None, None]


def _sql_in(statuses):
    values = [int(status) for status in statuses]
    return "(" + ",".join("?" * len(values)) + ")", values


def _query_show_statistics(today: int, display_specials: bool):
    """One pass over tv_episodes. Counts match the old per-show subqueries.

    Next and previous air dates are the minimum and maximum air dates in that
    same pass. SQLite MIN/MAX skip the nulls from rows that do not qualify.
    """
    snatched_sql, snatched_args = _sql_in(Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST)
    downloaded_sql, downloaded_args = _sql_in(Quality.DOWNLOADED + Quality.ARCHIVED)
    # Raw status values, not quality-qualified composites. That matches the old query.
    backlog_sql, backlog_args = _sql_in((SKIPPED, WANTED, FAILED))
    upcoming_sql, upcoming_args = _sql_in((UNAIRED, WANTED))
    season_sql = "" if display_specials else "AND season > 0"

    sql = f"""
        SELECT showid,
            SUM(CASE WHEN season > 0 AND episode > 0 AND airdate > 1 AND status IN {snatched_sql} THEN 1 ELSE 0 END) AS ep_snatched,
            SUM(CASE WHEN season > 0 AND episode > 0 AND airdate > 1 AND status IN {downloaded_sql} THEN 1 ELSE 0 END) AS ep_downloaded,
            SUM(CASE WHEN season > 0 AND episode > 0 AND airdate > 1 AND (
                (airdate <= ? AND status IN {backlog_sql})
                OR status IN {snatched_sql}
                OR status IN {downloaded_sql}
            ) THEN 1 ELSE 0 END) AS ep_total,
            MIN(CASE WHEN airdate >= ? {season_sql} AND status IN {upcoming_sql} THEN airdate END) AS ep_airs_next,
            MAX(CASE WHEN airdate > 1 {season_sql} AND status <> ? THEN airdate END) AS ep_airs_prev
        FROM tv_episodes
        GROUP BY showid
    """
    args = [
        *snatched_args,
        *downloaded_args,
        today,
        *backlog_args,
        *snatched_args,
        *downloaded_args,
        today,
        *upcoming_args,
        UNAIRED,
    ]
    sql_result = db.DBConnection().select(sql, args)

    show_stat = {}
    max_download_count = 1000
    for cur_result in sql_result:
        show_stat[cur_result["showid"]] = cur_result
        max_download_count = max(max_download_count, cur_result["ep_total"])

    return show_stat, max_download_count * 100


_CONTINUING_STATUS = re.compile(r"(?i)(?:new|returning)\s*series")
_ENDED_STATUS = re.compile(r"(?i)(?:nded)")


def _home_air(ordinal, show):
    """Format one home air date. An empty value, or ValueError/OSError, is an empty cell."""
    if not ordinal:
        return True, "", ""
    try:
        parsed = network_timezones.parse_date_time(ordinal, show.airs, show.network)
        air_date = scdatetime.scdatetime.convert_to_setting(parsed)
        return False, air_date.isoformat("T"), scdatetime.scdatetime.scfdate(air_date)
    except (ValueError, OSError):
        return True, "", ""


def home_show_row(show, stat):
    """Download text, progress, and air dates for one home-list show.

    ``stat`` is that show's ``show_statistics`` row, or None when it has no episode rows.
    A missing row still produces the unaired progress text.
    """
    cur_snatched = 0
    cur_downloaded = 0
    cur_total = 0
    download_stat = "0"
    download_stat_tip = ""
    next_ordinal = ""
    prev_ordinal = ""
    if stat is not None:
        next_ordinal = stat["ep_airs_next"]
        prev_ordinal = stat["ep_airs_prev"]
        cur_snatched = stat["ep_snatched"] or 0
        cur_downloaded = stat["ep_downloaded"] or 0
        cur_total = stat["ep_total"] or 0
        download_stat = str(cur_downloaded)
        download_stat_tip = _("Downloaded") + ": " + str(cur_downloaded)
        if cur_snatched:
            download_stat += "+" + str(cur_snatched)
            download_stat_tip += "&#013;" + _("Snatched") + ": " + str(cur_snatched)

    download_stat += " / " + str(cur_total)
    download_stat_tip += "&#013;" + _("Total") + ": " + str(cur_total)
    if cur_total:
        progressbar_percent = cur_downloaded * 100 / float(cur_total)
    else:
        progressbar_percent = 100.0
        download_stat_tip = _("Unaired")

    next_empty, next_iso, next_text = _home_air(next_ordinal, show)
    prev_empty, prev_iso, prev_text = _home_air(prev_ordinal, show)
    display_status = show.status
    if display_status:
        if _CONTINUING_STATUS.search(show.status):
            display_status = "Continuing"
        elif _ENDED_STATUS.search(show.status):
            display_status = "Ended"

    return {
        "next_empty": next_empty,
        "next_iso": next_iso,
        "next_text": next_text,
        "prev_empty": prev_empty,
        "prev_iso": prev_iso,
        "prev_text": prev_text,
        "download_stat": download_stat,
        "download_stat_tip": download_stat_tip,
        "progressbar_percent": progressbar_percent,
        "cur_total": cur_total,
        "show_size": show.show_size or 0,
        "display_status": display_status,
    }


def _home_rows(shows, anime, show_stat):
    rows = {}
    for show in (*shows, *anime):
        entry = show_stat.get(show.indexerid) if show_stat else None
        rows[show.indexerid] = home_show_row(show, entry)
    return rows


def display_show_scene_flags(show):
    """Scene columns are constant for the show. The episode loop used to recompute them on every row."""
    not_date_or_sport = not show.air_by_date and not show.is_sports
    scene = bool(not_date_or_sport and not show.is_anime and show.is_scene)
    scene_anime = bool(not_date_or_sport and show.is_anime and show.is_scene)
    return scene, scene_anime


def _copy_sql_row(row):
    # sqlite3.Row supports dict() even though iterating the row yields values.
    return dict(row)


def _episode_air(row, show):
    """Same air-date cases the displayShow cell used: a time, Never, or Unknown."""
    try:
        if int(row["airdate"]) > 1:
            air_date = datetime.datetime.fromordinal(row["airdate"])
            # Naive UTC epoch, the same instant utcfromtimestamp(0) produced in the template.
            if air_date > datetime.datetime(1970, 1, 1) and show.network:
                parsed = network_timezones.parse_date_time(row["airdate"], show.airs, show.network)
                air_date = scdatetime.scdatetime.convert_to_setting(parsed)
            return "time", air_date.isoformat("T"), scdatetime.scdatetime.scfdatetime(air_date)
        return "never", "", ""
    except Exception:
        return "unknown", "", ""


def _relative_episode_location(location, show_location):
    if location and show_location and location.lower().startswith(show_location.lower()):
        return location[len(show_location) + 1 :]
    return location


def _episode_download_url(location):
    filename = location
    for root_dir in settings.ROOT_DIRS.split("|")[1:]:
        if filename.startswith(root_dir):
            filename = filename.replace(root_dir, "").lstrip("/\\")
    return urllib.parse.urljoin(settings.DOWNLOAD_URL, urllib.parse.quote(filename))


def display_show_episodes(
    show,
    sql_results,
    ep_cats,
    scene_numbering,
    xem_numbering,
    scene_absolute_numbering,
    xem_absolute_numbering,
):
    """Episodes displayShow renders. Skips the rows the template used to continue past.

    The returned dicts keep the SQL columns and add the values that exec_py used to compute.
    The input rows are not mutated. Season tables close from ``curSeason``, not from the first database row.
    """
    rows = []
    show_specials = bool(settings.DISPLAY_SHOW_SPECIALS)
    show_location = show.get_location
    for current in sql_results:
        ep_str = str(current["season"]) + "x" + str(current["episode"])
        if ep_str not in ep_cats:
            continue
        if not show_specials and int(current["season"]) == 0:
            continue
        row = _copy_sql_row(current)
        default_season, default_episode, default_absolute_number = 0, 0, 0
        numbering_key = (row["season"], row["episode"])
        if numbering_key in xem_numbering:
            default_season, default_episode = xem_numbering[numbering_key]
        if row["absolute_number"] in xem_absolute_numbering:
            default_absolute_number = xem_absolute_numbering[row["absolute_number"]]
        if row["absolute_number"] in scene_absolute_numbering:
            sc_absolute = scene_absolute_numbering[row["absolute_number"]]
            default_absolute_numbering = False
        else:
            sc_absolute = default_absolute_number
            default_absolute_numbering = True
        if numbering_key in scene_numbering:
            season_number, episode_number = scene_numbering[numbering_key]
            default_episode_numbering = False
        else:
            season_number, episode_number = default_season, default_episode
            default_episode_numbering = True
        episode_location = _relative_episode_location(row["location"], show_location)
        episode_text = str(row["episode"])
        if episode_location:
            # Markup on the left escapes the path and number, same as the old template rewrite.
            episode_text = Markup('<span title="') + episode_location + Markup('" class="addQTip">') + episode_text + Markup("</span>")
        air_kind, air_iso, air_text = _episode_air(row, show)
        cur_status, cur_quality = Quality.splitCompositeStatus(int(row["status"]))
        download_url = ""
        if settings.DOWNLOAD_URL and row["location"]:
            download_url = _episode_download_url(row["location"])
        row.update(
            {
                "ep_str": ep_str,
                "default_season": default_season,
                "default_episode": default_episode,
                "default_absolute_number": default_absolute_number,
                "season_number": season_number,
                "episode_number": episode_number,
                "default_episode_numbering": default_episode_numbering,
                "sc_absolute": sc_absolute,
                "default_absolute_numbering": default_absolute_numbering,
                "episode_location": episode_location,
                "episode_text": episode_text,
                "air_kind": air_kind,
                "air_iso": air_iso,
                "air_text": air_text,
                "cur_status": cur_status,
                "cur_quality": cur_quality,
                "download_url": download_url,
            }
        )
        rows.append(row)
    return rows


EPISODE_PAGE_SIZE = 100


def clamp_episode_limit(limit) -> int:
    """One displayShow batch is at most ``EPISODE_PAGE_SIZE`` episodes."""
    value = try_int(limit, EPISODE_PAGE_SIZE)
    if value < 1 or value > EPISODE_PAGE_SIZE:
        return EPISODE_PAGE_SIZE
    return value


def collect_display_show_rows(show_obj, sql_results):
    """Rows displayShow can render, plus the header counts for the whole show.

    ``get_overview`` is the same filter ``display_show_episodes`` uses. The counts stay
    on the full show so the summary does not change while later batches are still loading.
    """
    ep_counts = {
        Overview.SKIPPED: 0,
        Overview.WANTED: 0,
        Overview.QUAL: 0,
        Overview.GOOD: 0,
        Overview.UNAIRED: 0,
        Overview.SNATCHED: 0,
        Overview.SNATCHED_PROPER: 0,
        Overview.SNATCHED_BEST: 0,
    }
    episode_categories = {}
    displayable = []
    for current_result in sql_results:
        current_episode_category = show_obj.get_overview(current_result["status"])
        if not current_episode_category:
            continue
        episode_categories[str(current_result["season"]) + "x" + str(current_result["episode"])] = current_episode_category
        ep_counts[current_episode_category] += 1
        displayable.append(current_result)
    return displayable, episode_categories, ep_counts


def _batch_cursor(season_text, episode_text):
    """``(season, episode)`` of the last row the client rendered, or None when either part is missing."""
    if season_text is None or episode_text is None:
        return None
    season_text = str(season_text).strip()
    episode_text = str(episode_text).strip()
    if not season_text or not episode_text:
        return None
    try:
        return int(season_text), int(episode_text)
    except (TypeError, ValueError):
        return None


def _row_after_episode_cursor(rows, season, episode):
    """Index of the first row after ``season`` x ``episode`` in newest-first order.

    An exact match resumes on the following row. If that episode was removed, the next
    older row is the resume point. Episodes inserted above the cursor stay off this page.
    """
    target = (int(season), int(episode))
    for index, row in enumerate(rows):
        key = (int(row["season"]), int(row["episode"]))
        if key == target:
            return index + 1
        if key < target:
            return index
    return len(rows)


def episode_batch_has_more(rows, offset, limit, *, after=None) -> bool:
    """True when another batch starts after this page.

    The number of rows already sent is not an index into ``rows``. Deleting episodes
    ahead of the cursor can drop the list length to that count while older episodes remain.
    """
    start = _row_after_episode_cursor(rows, after[0], after[1]) if after is not None else max(0, try_int(offset))
    return start + clamp_episode_limit(limit) < len(rows)


def split_display_episode_batch(rows, offset, limit, *, continue_season=None, after=None):
    """Split one page into rows that extend the open season and rows that open a new one.

    ``rows`` are already ordered newest first. Offset ``0`` has no open season, so every row
    starts a season block. A later page keeps appending while the season matches the row
    before the window. ``continue_season`` is the season the client still has open, and
    ``after`` is the last ``(season, episode)`` it rendered. The window then starts after
    that episode, so a fresh query cannot append the wrong season onto the last table.
    """
    offset = max(0, try_int(offset))
    limit = clamp_episode_limit(limit)
    start = _row_after_episode_cursor(rows, after[0], after[1]) if after is not None else offset
    window = list(rows[start : start + limit])
    if not window:
        return [], [], 0
    if continue_season is None:
        if start == 0:
            return [], window, len(window)
        season = int(rows[start - 1]["season"])
    else:
        season = int(continue_season)
    continued = []
    fresh = []
    for row in window:
        if not fresh and int(row["season"]) == season:
            continued.append(row)
        else:
            fresh.append(row)
    return continued, fresh, len(window)


def format_display_show_page(show_obj, rows, episode_categories):
    """Run ``display_show_episodes`` for one slice, with the show's scene and XEM maps."""
    scene, scene_anime = display_show_scene_flags(show_obj)
    indexerid = int(show_obj.indexerid)
    indexer = int(show_obj.indexer)
    scene_numbering = get_scene_numbering_for_show(indexerid, indexer)
    xem_numbering = get_xem_numbering_for_show(indexerid, indexer)
    scene_absolute_numbering = get_scene_absolute_numbering_for_show(indexerid, indexer)
    xem_absolute_numbering = get_xem_absolute_numbering_for_show(indexerid, indexer)
    episode_rows = display_show_episodes(
        show_obj,
        rows,
        episode_categories,
        scene_numbering,
        xem_numbering,
        scene_absolute_numbering,
        xem_absolute_numbering,
    )
    return {
        "episode_rows": episode_rows,
        "scene": scene,
        "scene_anime": scene_anime,
        "scene_numbering": scene_numbering,
        "xem_numbering": xem_numbering,
        "scene_absolute_numbering": scene_absolute_numbering,
        "xem_absolute_numbering": xem_absolute_numbering,
    }


def _partition_formatted_episodes(formatted, continued_source):
    continued_keys = {(int(row["season"]), int(row["episode"])) for row in continued_source}
    continued = []
    fresh = []
    for row in formatted:
        key = (int(row["season"]), int(row["episode"]))
        if key in continued_keys:
            continued.append(row)
        else:
            fresh.append(row)
    return continued, fresh


def display_show_episode_query(show_obj):
    """Episodes for one show, newest first. Specials follow ``DISPLAY_SHOW_SPECIALS``."""
    min_season = (1, 0)[settings.DISPLAY_SHOW_SPECIALS]
    main_db_con = db.DBConnection()
    return main_db_con.select(
        # Rows without an episode number are invalid; the startup sanity check reports them.
        "SELECT * FROM tv_episodes WHERE showid = ? AND season >= ? AND episode IS NOT NULL ORDER BY season DESC, episode DESC",
        [show_obj.indexerid, min_season],
    )


def cache_busted_image_url(static_url, show, which: str, bust: bool, stamp: int | None = None) -> str:
    """Return one cached artwork URL.

    ``static_url`` already adds ``?v=<digest>`` when the file exists, so a replaced
    file is a new URL. ``bust`` joins ``t`` with ``&`` when that query is present.
    """
    url = static_url(show.show_image_url(which))
    if not bust:
        return url
    joiner = "&" if "?" in url else "?"
    if stamp is None:
        stamp = int(time.time())
    return f"{url}{joiner}t={stamp}"


def show_image_urls(static_url, show, bust: bool) -> dict:
    """Poster, banner, and fanart URLs for displayShow.

    A normal view uses the ``?v=`` digest, so a replaced file is a new URL.
    After editShow, ``t`` is joined onto that URL for this response only. The page
    itself is ``no-store``, so the saved show fields are read again as well.
    """
    stamp = int(time.time())
    urls = {}
    for key, which in (("fanart_url", "fanart"), ("poster_url", "poster_thumb"), ("banner_url", "banner")):
        urls[key] = cache_busted_image_url(static_url, show, which, bust, stamp)
    return urls


@Route("/home(/?.*)", name="home")
class Home(WebRoot):
    def __init__(self, backend, back2=None):
        super().__init__(backend, back2)
        backend = None
        self.current_show = backend
        self.new_show_dir = None
        self.any_qualities = None
        self.best_qualities = None
        self.exceptions_list = None
        self.new_default_ep_status = None
        self.new_season_folders = None
        self.new_paused = None
        self.new_sports = None
        self.new_subtitles = None
        self.new_ignore_words = None
        self.new_prefer_words = None
        self.new_require_words = None
        self.new_anime = None
        self.new_scene = None
        self.new_air_by_date = None
        self.from_edit = None

    def _genericMessage(self, subject=None, message=None):
        t = PageTemplate(rh=self, filename="genericMessage.html")
        return t.render(message=message, subject=subject, topmenu="home", title="")

    @staticmethod
    def _getEpisode(show, season=None, episode=None, absolute=None):
        if not show:
            return None, _("Invalid show parameters")

        show_obj = Show.find(settings.show_list, int(show))

        if not show_obj:
            return None, _("Invalid show parameters")

        if absolute not in (None, ""):
            episode_object = show_obj.get_episode(absolute_number=absolute)
        elif season not in (None, "") and episode not in (None, ""):
            # Season 0 is Specials; treat 0 as a real season/episode value.
            episode_object = show_obj.get_episode(season, episode)
        else:
            return None, _("Invalid parameters")

        if not episode_object:
            return None, _("Episode couldn't be retrieved")

        return episode_object, ""

    @staticmethod
    def _root_dir_from_selection(selected_root):
        """Resolve a posted root-dir index to a path prefix.

        The All option posts ``-1``. Using that as a list index wraps to the last directory.
        """
        if not selected_root or not settings.ROOT_DIRS:
            return ""
        backend_dirs = settings.ROOT_DIRS.split("|")[1:]
        try:
            root_index = int(selected_root)
            if root_index < 0:
                return ""
            return backend_dirs[root_index]
        except (IndexError, ValueError, TypeError):
            return ""

    def index(self):
        t = PageTemplate(rh=self, filename="home.html")
        selected_root = self.get_body_argument("root", "")
        selected_root_dir = self._root_dir_from_selection(selected_root)

        shows = []
        anime = []
        for show in settings.show_list:
            if show.get_location.startswith(selected_root_dir):
                if settings.ANIME_SPLIT_HOME and show.is_anime:
                    anime.append(show)
                else:
                    shows.append(show)

        stats = self.show_statistics()
        return t.render(
            title=_("Home"),
            header=_("Show List"),
            topmenu="home",
            sorted_show_lists=[["Shows", shows], ["Anime", anime]],
            show_stat=stats[0],
            home_rows=_home_rows(shows, anime, stats[0]),
            max_download_count=stats[1],
            controller="home",
            action="index",
            selected_root=selected_root or "-1",
        )

    def filter(self):
        t = PageTemplate(rh=self, filename="home.html")

        selected_root = self.get_body_argument("root", "")
        page = try_int(self.get_argument("p", default="0"))
        limit = try_int(self.get_argument("limit", default="0"))
        kind = self.get_argument("type", "all")
        genre = self.get_argument("genre", "")
        if kind not in ("all", "series", "anime"):
            kind = "all"

        selected_root_dir = self._root_dir_from_selection(selected_root)

        shows_to_show = []
        skipped = 0
        for show in settings.show_list:
            if not show.get_location.startswith(selected_root_dir):
                continue

            if kind == "anime" and not show.is_anime:
                skipped += 1
                continue

            if kind == "series" and show.is_anime:
                skipped += 1
                continue

            if genre and genre.lower() not in show.genre:
                skipped += 1
                continue

            shows_to_show.append(show)
            if limit and len(shows_to_show) == limit:
                break

        logger.debug(f"skipped {skipped} shows due to filters: genre: {genre}, limit: {limit}, kind: {kind}")
        if limit:
            upper_slice = min(page * limit + limit, len(shows_to_show))
            lower_slice = min(page * limit, len(shows_to_show) - limit)

            number_of_pages = len(shows_to_show) // limit
            if len(shows_to_show) % limit:
                number_of_pages += 1

            logger.info(f"Split home into {number_of_pages} pages")
        else:
            upper_slice = len(shows_to_show) - 1
            lower_slice = 0

        shows = []
        anime = []
        for show in shows_to_show[lower_slice:upper_slice]:
            if settings.ANIME_SPLIT_HOME and show.is_anime:
                anime.append(show)
            else:
                shows.append(show)

        stats = self.show_statistics()
        return t.render(
            title=_("Home"),
            header=_("Show List"),
            topmenu="home",
            sorted_show_lists=[["Shows", shows], ["Anime", anime]],
            show_stat=stats[0],
            home_rows=_home_rows(shows, anime, stats[0]),
            max_download_count=stats[1],
            controller="home",
            action="index",
            selected_root=selected_root or "-1",
        )

    @staticmethod
    def show_statistics():
        """Episode counts and next/previous airdates for the home list.

        One grouped scan of ``tv_episodes``. The result is reused for 60 seconds.
        The cache key includes today's ordinal and whether specials are shown, so a
        status change appears on the next refresh after that minute.
        """
        today = sc_today().toordinal()
        display_specials = bool(settings.DISPLAY_SHOW_SPECIALS)
        now = time.monotonic()
        with _show_statistics_lock:
            stored_at, cached_today, cached_specials, cached_result = _show_statistics_cache
            if stored_at is not None and now - stored_at < _SHOW_STATISTICS_TTL_SECONDS and cached_today == today and cached_specials == display_specials:
                return cached_result
            result = _query_show_statistics(today, display_specials)
            _show_statistics_cache[:] = (time.monotonic(), today, display_specials, result)
            return result

    def is_alive(self):
        callback = self.get_query_argument("callback")
        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
        self.set_header("Content-Type", "text/javascript")
        self.set_header("Access-Control-Allow-Origin", "*")
        self.set_header("Access-Control-Allow-Headers", "x-requested-with")

        if settings.started:
            return callback + "(" + json.dumps({"msg": str(settings.PID)}) + ");"

        return callback + "(" + json.dumps({"msg": "nope"}) + ");"

    @staticmethod
    def haveKODI():
        return settings.USE_KODI and settings.KODI_UPDATE_LIBRARY

    @staticmethod
    def havePLEX():
        return settings.USE_PLEX_SERVER and settings.PLEX_UPDATE_LIBRARY

    @staticmethod
    def haveEMBY():
        return settings.USE_EMBY

    @staticmethod
    def haveJELLYFIN():
        return settings.USE_JELLYFIN

    @staticmethod
    def haveTORRENT():
        host_good = (settings.TORRENT_HOST[:5] == "http:", settings.TORRENT_HOST[:5] == "https")[settings.ENABLE_HTTPS]
        return bool(settings.USE_TORRENTS and settings.TORRENT_METHOD != "blackhole" and host_good)

    def testSABnzbd(self):
        # self.set_header('Cache-Control', 'max-age=0,no-cache,no-store')
        username = self.get_body_argument("username")
        password = filters.unhide(settings.SAB_PASSWORD, self.get_body_argument("password"))
        apikey = filters.unhide(settings.SAB_APIKEY, self.get_body_argument("apikey"))

        host = config.clean_url(self.get_body_argument("host"))
        connection, access_msg = sab.get_sab_acces_method(host)
        if connection:
            authed, auth_msg = sab.test_client_connection(host, username, password, apikey)
            if authed:
                return _("Success. Connected and authenticated")

            return _("Authentication failed. SABnzbd expects") + " '" + access_msg + "' " + _("as authentication method") + ", '" + auth_msg + "'"

        return _("Unable to connect to host")

    @staticmethod
    def __torrent_test(host, username, password, method):
        client = clients.getClientInstance(method)
        result, message = client(host, username, password).test_client_connection()
        return message

    def testDSM(self):
        host = config.clean_url(self.get_body_argument("host"))
        username = self.get_body_argument("username")
        password = filters.unhide(settings.SYNOLOGY_DSM_PASSWORD, self.get_body_argument("password"))
        return self.__torrent_test(host, username, password, "download_station")

    def testTorrent(self):
        torrent_method = self.get_body_argument("torrent_method")
        host = config.clean_url(self.get_body_argument("host"))
        username = self.get_body_argument("username")
        from sickchill.plugins.clients.config import stored_client_password

        stored = stored_client_password(settings.CFG, torrent_method, fallback=settings.TORRENT_PASSWORD)
        password = filters.unhide(stored, self.get_body_argument("password"))
        return self.__torrent_test(host, username, password, torrent_method)

    def testFreeMobile(self):
        freemobile_id = self.get_body_argument("freemobile_id")
        freemobile_apikey = filters.unhide(settings.FREEMOBILE_APIKEY, self.get_body_argument("freemobile_apikey"))

        result, message = notifiers.freemobile_notifier.test_notify(freemobile_id, freemobile_apikey)
        if result:
            return _("SMS sent successfully")

        return _("Problem sending SMS: {message}".format(message=message))

    def testTelegram(self):
        telegram_id = self.get_body_argument("telegram_id")
        telegram_apikey = filters.unhide(settings.TELEGRAM_APIKEY, self.get_body_argument("telegram_apikey"))
        result, message = notifiers.telegram_notifier.test_notify(telegram_id, telegram_apikey)
        if result:
            return _("Telegram notification succeeded. Check your Telegram clients to make sure it worked")

        return _("Error sending Telegram notification: {message}".format(message=message))

    def testJoin(self):
        join_id = self.get_body_argument("join_id")
        join_apikey = filters.unhide(settings.JOIN_APIKEY, self.get_body_argument("join_apikey"))

        result, message = notifiers.join_notifier.test_notify(join_id, join_apikey)
        if result:
            return _("join notification succeeded. Check your join clients to make sure it worked")

        return _("Error sending join notification: {message}".format(message=message))

    def testProwl(self):
        prowl_api = self.get_query_argument("prowl_api")
        prowl_priority = self.get_query_argument("prowl_priority")
        result = notifiers.prowl_notifier.test_notify(prowl_api, prowl_priority)
        if result:
            return _("Test prowl notice sent successfully")

        return _("Test prowl notice failed")

    def testPushover(self):
        user_key = self.get_query_argument("userKey")
        api_key = self.get_query_argument("apiKey")

        result = notifiers.pushover_notifier.test_notify(user_key, api_key)
        if result:
            return _("Pushover notification succeeded. Check your Pushover clients to make sure it worked")

        return _("Error sending Pushover notification")

    def testGotify(self):
        host = self.get_body_argument("host")
        host = config.clean_url(host)
        authorization_token = self.get_body_argument("authorizationToken")
        result, message = notifiers.gotify_notifier.test_notify(host, authorization_token)
        logger.debug(f"Gotify result: {result} {message}")
        if result:
            return _("Gotify notification succeeded. Check your Gotify clients to make sure it worked.")

        return _("Error sending Gotify notification. {message}".format(message=message))

    @staticmethod
    def twitterStep1():
        # noinspection PyProtectedMember
        return notifiers.twitter_notifier._get_authorization()

    def twitterStep2(self):
        key = self.get_query_argument("key")
        # noinspection PyProtectedMember
        result = notifiers.twitter_notifier._get_credentials(key)
        logger.info(f"result: {result}")
        if result:
            return _("Key verification successful")

        return _("Unable to verify key")

    @staticmethod
    def testTwitter():
        result = notifiers.twitter_notifier.test_notify()
        if result:
            return _("Tweet successful, check your twitter to make sure it worked")

        return _("Error sending tweet")

    @staticmethod
    def testSlack():
        result = notifiers.slack_notifier.test_notify()
        if result:
            return _("Slack message successful")

        return _("Slack message failed")

    @staticmethod
    def testMattermost():
        result = notifiers.mattermost_notifier.test_notify()
        if result:
            return _("Mattermost message successful")

        return _("Mattermost message failed")

    @staticmethod
    def testMattermostBot():
        result = notifiers.mattermostbot_notifier.test_notify()
        if result:
            return _("Mattermost Bot message successful")

        return _("Mattermost Bot message failed")

    @staticmethod
    def testRocketChat():
        result = notifiers.rocketchat_notifier.test_notify()
        if result:
            return _("Rocket.Chat message successful")

        return _("Rocket.Chat message failed")

    @staticmethod
    def testMatrix():
        result = notifiers.matrix_notifier.test_notify()
        if result:
            return _("Matrix message successful")

        return _("Matrix message failed")

    def testDiscord(self):
        webhook = self.get_body_argument("webhook")
        name = self.get_body_argument("name")
        avatar = self.get_body_argument("avatar")
        tts = self.get_body_argument("tts")

        if GenericProvider.invalid_url(webhook):
            return _("Invalid URL for webhook")

        result = notifiers.discord_notifier.test_notify(webhook, name, avatar, tts)
        if result:
            return _("Discord message successful")

        return _("Discord message failed")

    def testKODI(self):
        username = self.get_query_argument("username")
        host = config.clean_hosts(self.get_query_argument("host"))
        password = filters.unhide(settings.KODI_PASSWORD, self.get_query_argument("password"))

        results = notifiers.kodi_notifier.test_notify(unquote_plus(host), username, password)
        final_results = [
            _("Test KODI notice {result} to {kodi_host}").format(kodi_host=host, result=("failed", "sent successfully")[result])
            for host, result in results.items()
        ]

        return "<br>\n".join(final_results)

    def testPHT(self):
        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")

        username = self.get_query_argument("username")
        host = config.clean_hosts(self.get_query_argument("host"))
        password = filters.unhide(settings.PLEX_CLIENT_PASSWORD, self.get_query_argument("password"))

        final_result = ""
        for cur_host in [x.strip() for x in host.split(",")]:
            cur_result = notifiers.plex_notifier.test_notify_pht(unquote_plus(cur_host), username, password)
            if len(cur_result.split(":")) > 2 and "OK" in cur_result.split(":")[2]:
                final_result += _("Successful test notice sent to Plex Home Theater ... {plex_clients}").format(plex_clients=unquote_plus(cur_host))
            else:
                final_result += _("Test failed for Plex Home Theater ... {plex_clients}").format(plex_clients=unquote_plus(cur_host))
            final_result += "<br>" + "\n"

        ui.notifications.message(_("Tested Plex Home Theater(s)") + ":", unquote_plus(host.replace(",", ", ")))

        return final_result

    def testPMS(self):
        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")

        username = self.get_query_argument("username")
        host = config.clean_hosts(self.get_query_argument("host"))
        password = filters.unhide(settings.PLEX_SERVER_PASSWORD, self.get_query_argument("password"))
        plex_server_token = self.get_query_argument("plex_server_token")

        final_result = ""

        cur_result = notifiers.plex_notifier.test_notify_pms(unquote_plus(host), username, password, plex_server_token)
        if cur_result is None:
            final_result += _("Successful test of Plex Media Server(s) ... {plex_servers}").format(plex_servers=unquote_plus(host.replace(",", ", ")))
        elif cur_result is False:
            final_result += _("Test failed, No Plex Media Server host specified")
        else:
            final_result += _("Test failed for Plex Media Server(s) ... {plex_servers}").format(plex_servers=unquote_plus(str(cur_result).replace(",", ", ")))
        final_result += "<br>" + "\n"

        ui.notifications.message(_("Tested Plex Media Server host(s)") + ":", unquote_plus(host.replace(",", ", ")))

        return final_result

    @staticmethod
    def testLibnotify():
        if notifiers.libnotify_notifier.test_notify():
            return _("Tried sending desktop notification via libnotify")
        return notifiers.libnotify_notifier.diagnose()

    def testEMBY(self):
        host = config.clean_url(self.get_query_argument("host"))
        emby_apikey = filters.unhide(settings.EMBY_APIKEY, self.get_query_argument("emby_apikey"))
        result = notifiers.emby_notifier.test_notify(host, emby_apikey)
        if result:
            return _("Test notice sent successfully to {emby_host}").format(emby_host=unquote_plus(host))

        return _("Test notice failed to {emby_host}").format(emby_host=unquote_plus(host))

    def testJELLYFIN(self):
        host = config.clean_url(self.get_query_argument("host"))
        jellyfin_apikey = filters.unhide(settings.JELLYFIN_APIKEY, self.get_query_argument("jellyfin_apikey"))
        result = notifiers.jellyfin_notifier.test_notify(host, jellyfin_apikey)
        if result:
            return _("Test notice sent successfully to {jellyfin_host}").format(jellyfin_host=unquote_plus(host))

        return _("Test notice failed to {jellyfin_host}").format(jellyfin_host=unquote_plus(host))

    def testNMJ(self):
        host = config.clean_host(self.get_body_argument("host"))
        database = self.get_body_argument("database")
        mount = self.get_body_argument("mount")

        result = notifiers.nmj_notifier.test_notify(unquote_plus(host), database, mount)
        if result:
            return _("Successfully started the scan update")

        return _("Test failed to start the scan update")

    def settingsNMJ(self):
        host = config.clean_host(self.get_body_argument("host"))
        result = notifiers.nmj_notifier.notify_settings(unquote_plus(host))
        if result:
            return '{{"message": _("Got settings from {host}"), "database": "{database}", "mount": "{mount}"}}'.format(
                host=host, database=settings.NMJ_DATABASE, mount=settings.NMJ_MOUNT
            )

        return '{"message": _("Failed! Make sure your Popcorn is on and NMJ is running. (see Log & Errors -> Debug for detailed info)"), "database": "", "mount": ""}'

    def testNMJv2(self):
        host = config.clean_host(self.get_body_argument("host"))
        result = notifiers.nmjv2_notifier.test_notify(unquote_plus(host))
        if result:
            return _("Test notice sent successfully to {nmj2_host}").format(nmj2_host=unquote_plus(host))

        return _("Test notice failed to {nmj2_host}").format(nmj2_host=unquote_plus(host))

    def settingsNMJv2(self):
        host = config.clean_host(self.get_body_argument("host"))
        dbloc = self.get_body_argument("dbloc")
        instance = self.get_body_argument("instance")
        result = notifiers.nmjv2_notifier.notify_settings(unquote_plus(host), dbloc, instance)
        if result:
            return '{{"message": _("NMJ Database found at: {host}"), "database": "{database}"}}'.format(host=host, database=settings.NMJv2_DATABASE)

        return '{{"message": _("Unable to find NMJ Database at location: {dbloc}. Is the right location selected and PCH running?"), "database": ""}}'.format(
            dbloc=dbloc
        )

    def getTraktToken(self):
        trakt_pin = self.get_body_argument("trakt_pin")
        trakt_api = TraktAPI(settings.SSL_VERIFY, settings.TRAKT_TIMEOUT)
        response = trakt_api.traktToken(trakt_pin)
        if response:
            return _("Trakt Authorized")
        return _("Trakt Not Authorized!")

    def startTraktDeviceAuth(self):
        """Kick off the Trakt OAuth Device Code flow.

        Returns a JSON payload with the ``user_code`` and ``verification_url`` to display
        to the user, plus the ``device_code`` and polling ``interval`` used by the browser
        to call :meth:`pollTraktDeviceAuth`.
        """
        trakt_api = TraktAPI(settings.SSL_VERIFY, settings.TRAKT_TIMEOUT)
        try:
            payload = trakt_api.device_code_start()
        except traktException as error:
            logger.warning(f"Trakt device code start failed: {error}")
            self.set_header("Content-Type", "application/json")
            return json.dumps({"error": str(error)})
        self.set_header("Content-Type", "application/json")
        return json.dumps(
            {
                "device_code": payload.get("device_code"),
                "user_code": payload.get("user_code"),
                "verification_url": payload.get("verification_url"),
                "expires_in": payload.get("expires_in"),
                "interval": payload.get("interval", 5),
            }
        )

    def pollTraktDeviceAuth(self):
        """Poll Trakt once for a pending device code authorization.

        Returns a small JSON payload:
        ``{"status": "authorized"|"pending"|"expired"|"slow_down"|"error", ...}``.
        The browser polls this at ``interval`` seconds until it stops receiving ``pending``
        (or ``slow_down``, which should increase the poll interval and retry).
        """
        device_code = self.get_body_argument("device_code", default="")
        self.set_header("Content-Type", "application/json")
        if not device_code:
            return json.dumps({"status": "error", "message": _("Missing device_code")})

        trakt_api = TraktAPI(settings.SSL_VERIFY, settings.TRAKT_TIMEOUT)
        try:
            if trakt_api.device_code_poll(device_code):
                return json.dumps({"status": "authorized"})
            return json.dumps({"status": "error", "message": _("Unknown error")})
        except traktDeviceCodePendingException:
            return json.dumps({"status": "pending"})
        except traktDeviceCodeExpiredException:
            return json.dumps({"status": "expired"})
        except traktRateLimitException as error:
            return json.dumps({"status": "slow_down", "message": str(error)})
        except traktException as error:
            return json.dumps({"status": "error", "message": str(error)})

    def testTrakt(self):
        username = self.get_body_argument("username")
        blacklist_name = self.get_body_argument("blacklist_name")
        return notifiers.trakt_notifier.test_notify(username, blacklist_name)

    def testFlareSolverr(self):
        uri = self.get_body_argument("flaresolverr_uri")
        logger.debug(_("Checking flaresolverr uri: {uri}").format(uri=uri))
        try:
            requests.head(uri, timeout=30)
            result = _("Successfully connected to flaresolverr, this is experimental!")
        except (requests.ConnectionError, requests.RequestException):
            result = _("Failed to connect to flaresolverr")

        logger.debug(_("Flaresolverr result: {result}").format(result=result))
        return result

    @staticmethod
    def loadShowNotifyLists():
        main_db_con = db.DBConnection()
        rows = main_db_con.select("SELECT indexer_id, show_name, notify_list FROM tv_shows ORDER BY show_name")

        data = {}
        for r in rows:
            notify_list = {"emails": "", "prowlAPIs": ""}
            if r["notify_list"] and len(r["notify_list"]) > 0:
                # First, handle legacy format (emails only)
                if r["notify_list"][0] != "{":
                    notify_list["emails"] = r["notify_list"]
                else:
                    notify_list = dict(ast.literal_eval(r["notify_list"]))

            data[r["indexer_id"]] = {
                "id": r["indexer_id"],
                "name": r["show_name"],
                "list": notify_list["emails"],
                "prowl_notify_list": notify_list["prowlAPIs"],
            }
        data["_size"] = len(data)
        return json.dumps(data)

    def saveShowNotifyList(self):
        show = self.get_body_argument("show")
        main_db_con = db.DBConnection()
        rows = main_db_con.select("SELECT indexer_id, notify_list FROM tv_shows WHERE indexer_id = ?", [show])
        # Get existing data from db for both email and prowl
        data = {}

        for r in rows:
            notify_list = {"emails": "", "prowlAPIs": ""}
            if r["notify_list"] and len(r["notify_list"]) > 0:
                # First, handle legacy format (emails only)
                if r["notify_list"][0] != "{":
                    notify_list["emails"] = r["notify_list"]
                else:
                    notify_list = dict(ast.literal_eval(r["notify_list"]))
            data = {"id": r["indexer_id"], "email_list": notify_list["emails"], "prowl_list": notify_list["prowlAPIs"]}

        show_email = data["email_list"]
        show_prowl = data["prowl_list"]

        # Change email or prowl with new or keep the existing
        emails = self.get_body_argument("emails", show_email)
        prowl_apis = self.get_body_argument("prowlAPIs", show_prowl)

        entries = {"emails": emails, "prowlAPIs": prowl_apis}

        # TODO: Split emails and do validate.email
        if emails or prowl_apis:
            result = main_db_con.action("UPDATE tv_shows SET notify_list = ? WHERE indexer_id = ?", [str(entries), show])
        else:
            result = main_db_con.action("UPDATE tv_shows SET notify_list = Null WHERE indexer_id = ?", [show])

        if not result:
            return "ERROR"
        return "OK"

    def testEmail(self):
        port = self.get_body_argument("port")
        smtp_from = self.get_body_argument("smtp_from")
        use_tls = self.get_body_argument("use_tls")
        user = self.get_body_argument("user")
        pwd = filters.unhide(settings.EMAIL_PASSWORD, self.get_body_argument("pwd"))
        to = self.get_body_argument("to")

        host = config.clean_host(self.get_body_argument("host"))

        if notifiers.email_notifier.test_notify(host, port, smtp_from, use_tls, user, pwd, to):
            return _("Test email sent successfully! Check inbox.")

        return _("ERROR: {last_error}").format(last_error=notifiers.email_notifier.last_err)

    def testPushbullet(self):
        api = self.get_body_argument("api")
        result = notifiers.pushbullet_notifier.test_notify(api)
        if result:
            return _("Pushbullet notification succeeded. Check your device to make sure it worked")

        return _("Error sending Pushbullet notification")

    def getPushbulletDevices(self):
        api = self.get_body_argument("api")

        result = notifiers.pushbullet_notifier.get_devices(api)
        if result:
            return result

        return _("Error sending Pushbullet notification")

    def getPushbulletChannels(self):
        api = self.get_body_argument("api")
        result = notifiers.pushbullet_notifier.get_channels(api)
        if result:
            return result

        return _("Error sending Pushbullet notification")

    def status(self):
        tvdir_free = helpers.disk_usage_hr(settings.TV_DOWNLOAD_DIR)
        root_dir = {}

        if settings.ROOT_DIRS:
            backend_dirs = settings.ROOT_DIRS.split("|")[1:]
        else:
            backend_dirs = []

        if backend_dirs:
            for subject in backend_dirs:
                root_dir[subject] = helpers.disk_usage_hr(subject)

        t = PageTemplate(rh=self, filename="status.html")
        return t.render(
            title=_("Status"),
            header=_("Status"),
            topmenu="system",
            tvdirFree=tvdir_free,
            rootDir=root_dir,
            controller="home",
            action="status",
        )

    def shutdown(self):
        pid = self.get_query_argument("pid")
        if not Shutdown.stop(pid):
            return self.redirect("/" + settings.DEFAULT_PAGE + "/")

        title = "Shutting down"
        message = "SickChill is shutting down..."

        return self._genericMessage(title, message)

    def restart(self):
        pid = self.get_query_argument("pid")
        if not Restart.restart(pid):
            return self.redirect("/" + settings.DEFAULT_PAGE + "/")

        t = PageTemplate(rh=self, filename="restart.html")

        return t.render(
            title=_("Home"),
            header=_("Restarting SickChill"),
            topmenu="system",
            controller="home",
            action="restart",
        )

    def updateCheck(self):
        pid = self.get_query_argument("pid")
        if settings.DISABLE_UPDATER or str(pid) != str(settings.PID):
            return self.redirect("/" + settings.DEFAULT_PAGE + "/")

        settings.versionCheckScheduler.action.check_for_new_version(force=True)
        settings.versionCheckScheduler.action.check_for_new_news()

        return self.redirect("/" + settings.DEFAULT_PAGE + "/")

    def update(self, pid):
        if settings.DISABLE_UPDATER or str(pid) != str(settings.PID):
            return self.redirect("/" + settings.DEFAULT_PAGE + "/")

        updater = UpdateManager()
        if updater.backup():
            if updater.update():
                # do a hard restart
                settings.events.put(settings.events.SystemEvent.RESTART)

                t = PageTemplate(rh=self, filename="restart.html")
                return t.render(
                    title=_("Home"),
                    header=_("Restarting SickChill"),
                    topmenu="home",
                    controller="home",
                    action="restart",
                )

            return self._genericMessage(_("Update Failed"), _("Update wasn't successful, not restarting. Check your log for more information."))

        return self.redirect("/" + settings.DEFAULT_PAGE + "/")

    @staticmethod
    def compare_db_version():
        update_manager = UpdateManager()
        db_status = update_manager.compare_db_version()

        if db_status == "upgrade":
            logger.debug("New version has a new DB version - Upgrade")
            return json.dumps({"status": "success", "message": "upgrade"})
        elif db_status == "equal":
            logger.debug("New version has the same DB version - Equal")
            return json.dumps({"status": "success", "message": "equal"})
        elif db_status == "downgrade":
            logger.debug("New version has an old DB version - Downgrade")
            return json.dumps({"status": "success", "message": "downgrade"})

        logger.exception("Couldn't compare DB version.")
        return json.dumps({"status": "error", "message": "General exception"})

    def displayShow(self):
        show = self.get_query_argument("show")

        from_edit = self.get_query_argument("from_edit", default="0") == "1"

        if from_edit:
            # Force fresh page + images
            self.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.set_header("Pragma", "no-cache")
            self.set_header("Expires", "0")

        try:
            show_obj = Show.find(settings.show_list, int(show))
        except (ValueError, TypeError):
            return self._genericMessage(_("Error"), _("Invalid show ID: {show}").format(show=str(show)))

        if not show_obj:
            return self._genericMessage(_("Error"), _("Show not in show list"))

        main_db_con = db.DBConnection()
        season_results = main_db_con.select(
            "SELECT DISTINCT season FROM tv_episodes WHERE showid = ? AND season IS NOT NULL ORDER BY season DESC", [show_obj.indexerid]
        )

        sql_results = display_show_episode_query(show_obj)

        t = PageTemplate(rh=self, filename="displayShow.html")
        submenu = [{"title": _("Edit"), "path": f"home/editShow?show={show_obj.indexerid}", "icon": "fa fa-pencil"}]

        try:
            show_location = (show_obj.location, True)
        except ShowDirectoryNotFoundException:
            show_location = (show_obj.get_location, False)

        show_message = ""

        if settings.showQueueScheduler.action.is_being_added(show_obj):
            show_message = _("This show is in the process of being downloaded - the info below is incomplete.")

        elif settings.showQueueScheduler.action.is_being_updated(show_obj):
            show_message = _("The information on this page is in the process of being updated.")

        elif settings.showQueueScheduler.action.is_being_refreshed(show_obj):
            show_message = _("The episodes below are currently being refreshed from disk")

        elif settings.showQueueScheduler.action.is_being_tba_names(show_obj):
            show_message = _("Currently updating TBA episode names for this show")

        elif settings.showQueueScheduler.action.is_being_subtitled(show_obj):
            show_message = _("Currently downloading subtitles for this show")

        elif settings.showQueueScheduler.action.is_in_refresh_queue(show_obj):
            show_message = _("This show is queued to be refreshed.")

        elif settings.showQueueScheduler.action.is_in_update_queue(show_obj):
            show_message = _("This show is queued and awaiting an update.")

        elif settings.showQueueScheduler.action.is_in_tba_names_queue(show_obj):
            show_message = _("This show is queued and awaiting a TBA episode name update.")

        elif settings.showQueueScheduler.action.is_in_subtitle_queue(show_obj):
            show_message = _("This show is queued and awaiting subtitles download.")

        if not settings.showQueueScheduler.action.is_being_added(show_obj) and not settings.showQueueScheduler.action.is_being_updated(show_obj):
            if show_obj.paused:
                submenu.append({"title": _("Resume"), "path": f"home/togglePause?show={show_obj.indexerid}", "icon": "fa fa-play"})
            else:
                submenu.append({"title": _("Pause"), "path": f"home/togglePause?show={show_obj.indexerid}", "icon": "fa fa-pause"})

            submenu.append(
                {
                    "title": _("Remove"),
                    "path": f"home/deleteShow?show={show_obj.indexerid}",
                    "class": "removeshow",
                    "confirm": True,
                    "icon": "fa fa-trash",
                }
            )
            submenu.append({"title": _("Re-scan files"), "path": f"home/refreshShow?show={show_obj.indexerid}&force=1", "icon": "fa fa-refresh"})
            submenu.append({"title": _("Force Full Update"), "path": f"home/updateShow?show={show_obj.indexerid}&force=1", "icon": "fa fa-exchange"})
            submenu.append(
                {
                    "title": _("Update show in KODI"),
                    "path": f"home/updateKODI?show={show_obj.indexerid}",
                    "requires": self.haveKODI(),
                    "icon": "menu-icon-kodi",
                }
            )
            submenu.append(
                {
                    "title": _("Update show in Emby"),
                    "path": f"home/updateEMBY?show={show_obj.indexerid}",
                    "requires": self.haveEMBY(),
                    "icon": "menu-icon-emby",
                }
            )
            submenu.append(
                {
                    "title": _("Update show in Jellyfin"),
                    "path": f"home/updateJELLYFIN?show={show_obj.indexerid}",
                    "requires": self.haveJELLYFIN(),
                    "icon": "menu-icon-jellyfin",
                }
            )
            if season_results and int(season_results[-1]["season"]) == 0:
                if settings.DISPLAY_SHOW_SPECIALS:
                    submenu.append(
                        {
                            "title": _("Hide specials"),
                            "path": f"home/toggleDisplayShowSpecials/?show={show_obj.indexerid}",
                            "confirm": True,
                            "icon": "fa fa-times",
                        }
                    )
                else:
                    submenu.append(
                        {
                            "title": _("Show specials"),
                            "path": f"home/toggleDisplayShowSpecials/?show={show_obj.indexerid}",
                            "confirm": True,
                            "icon": "fa fa-check",
                        }
                    )

            submenu.append(
                {
                    "title": _("Update TBA Names"),
                    "path": f"home/updateTBANames?show={show_obj.indexerid}",
                    "icon": "fa fa-pencil-square-o",
                }
            )

            submenu.append({"title": _("Preview Rename"), "path": f"home/testRename?show={show_obj.indexerid}", "icon": "fa fa-tag"})

            if settings.USE_SUBTITLES and show_obj.subtitles and not settings.showQueueScheduler.action.is_being_subtitled(show_obj):
                submenu.append({"title": _("Download Subtitles"), "path": f"home/subtitleShow?show={show_obj.indexerid}", "icon": "fa fa-language"})

        displayable, episode_categories, ep_counts = collect_display_show_rows(show_obj, sql_results)
        total_episodes = len(displayable)
        has_more_episodes = total_episodes > EPISODE_PAGE_SIZE
        page_rows = displayable[:EPISODE_PAGE_SIZE] if has_more_episodes else displayable
        loaded_count = len(page_rows)
        initial_limit = EPISODE_PAGE_SIZE

        shows = []
        anime = []
        for show in settings.show_list:
            if settings.ANIME_SPLIT_HOME and show.is_anime:
                anime.append(show)
            else:
                shows.append(show)

        bwl = None
        if show_obj.is_anime:
            bwl = show_obj.release_groups

        show_obj.exceptions = sickchill.show.scene_exceptions.get_scene_exceptions(show_obj.indexerid)

        indexerid = int(show_obj.indexerid)

        # Delete any previous occurrences
        for index, recentShow in enumerate(settings.SHOWS_RECENT):
            if recentShow["indexerid"] == indexerid:
                del settings.SHOWS_RECENT[index]

        # Only track 5 most recent shows
        del settings.SHOWS_RECENT[4:]

        # Insert most recent show
        settings.SHOWS_RECENT.insert(
            0,
            {
                "indexerid": indexerid,
                "name": show_obj.name,
            },
        )

        formatted = format_display_show_page(show_obj, page_rows, episode_categories)
        scene = formatted["scene"]
        scene_anime = formatted["scene_anime"]
        scene_numbering = formatted["scene_numbering"]
        xem_numbering = formatted["xem_numbering"]
        scene_absolute_numbering = formatted["scene_absolute_numbering"]
        xem_absolute_numbering = formatted["xem_absolute_numbering"]
        episode_rows = formatted["episode_rows"]
        # The from_edit response is no-store, so saved fields reload. t= fetches a replaced image.
        image_urls = show_image_urls(self.static_url, show_obj, from_edit)

        # Season order label: same series-specific TVDB names as editShow (Aired Order, platform titles, …)
        seasons_order_slug = getattr(show_obj, "resolved_seasons_order", None) or getattr(show_obj, "seasons_order", None)
        if not seasons_order_slug:
            seasons_order_slug = "dvd" if show_obj.dvdorder else "default"
        if seasons_order_slug == "official":
            seasons_order_slug = "default"
        seasons_order_label = seasons_order_slug
        try:
            seasons_order_label = show_obj.idxr.seasons_order_label(show_obj.indexerid, seasons_order_slug, allow_fetch=False)
        except Exception as error:
            logger.debug(f"Could not resolve seasons_order label for {show_obj.indexerid}: {error}")
            # Keep slug as display fallback (do not call private helpers)

        return t.render(
            submenu=submenu,
            show_location=show_location,
            show_message=show_message,
            show=show_obj,
            sql_results=sql_results,
            episode_rows=episode_rows,
            scene=scene,
            scene_anime=scene_anime,
            fanart_url=image_urls["fanart_url"],
            poster_url=image_urls["poster_url"],
            banner_url=image_urls["banner_url"],
            seasonResults=season_results,
            sorted_show_lists=[["Shows", shows], ["Anime", anime]],
            bwl=bwl,
            ep_counts=ep_counts,
            epCats=episode_categories,
            all_scene_exceptions=show_obj.exceptions,
            scene_numbering=scene_numbering,
            xem_numbering=xem_numbering,
            scene_absolute_numbering=scene_absolute_numbering,
            xem_absolute_numbering=xem_absolute_numbering,
            seasons_order_slug=seasons_order_slug,
            seasons_order_label=seasons_order_label,
            title=show_obj.name,
            controller="home",
            action="displayShow",
            from_edit=from_edit,
            has_more_episodes=has_more_episodes,
            total_episodes=total_episodes,
            initial_limit=initial_limit,
            loaded_count=loaded_count,
            episode_append=False,
        )

    def displayShowEpisodes(self):
        """HTML for the next displayShow batch. The first page is rendered by ``displayShow``."""
        show = self.get_query_argument("show")
        offset = try_int(self.get_query_argument("offset", default="0"))
        limit = clamp_episode_limit(self.get_query_argument("limit", default=str(EPISODE_PAGE_SIZE)))
        from_edit = self.get_query_argument("from_edit", default="0") == "1"
        if from_edit:
            self.set_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.set_header("Pragma", "no-cache")
            self.set_header("Expires", "0")

        try:
            show_obj = Show.find(settings.show_list, int(show))
        except (ValueError, TypeError):
            show_obj = None
        if not show_obj:
            self.set_status(404)
            return ""

        sql_results = display_show_episode_query(show_obj)
        displayable, categories, _counts = collect_display_show_rows(show_obj, sql_results)
        cursor = _batch_cursor(self.get_query_argument("last_season", default=""), self.get_query_argument("last_episode", default=""))
        continued_source, fresh_source, consumed = split_display_episode_batch(
            displayable,
            offset,
            limit,
            continue_season=None if cursor is None else cursor[0],
            after=cursor,
        )
        formatted = format_display_show_page(show_obj, continued_source + fresh_source, categories)
        continued, fresh = _partition_formatted_episodes(formatted["episode_rows"], continued_source)
        next_offset = max(0, try_int(offset)) + consumed
        has_more = episode_batch_has_more(displayable, offset, limit, after=cursor)
        t = PageTemplate(rh=self, filename="inc_display_show_episode_batch.html")
        return t.render(
            show=show_obj,
            continue_rows=continued,
            season_rows=fresh,
            episode_rows=fresh,
            episode_append=True,
            sql_results=sql_results,
            scene=formatted["scene"],
            scene_anime=formatted["scene_anime"],
            epCats=categories,
            batch_count=consumed,
            batch_has_more=int(has_more),
            batch_next_offset=next_offset,
            total_episodes=len(displayable),
        )

    def plotDetails(self):
        show = self.get_query_argument("show")
        season = self.get_query_argument("season")
        episode = self.get_query_argument("episode")
        main_db_con = db.DBConnection()
        result = main_db_con.select_one(
            "SELECT description FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?", (int(show), int(season), int(episode))
        )
        return result["description"] if result else "Episode not found."

    def editShow(self, direct_call=False):
        """Edit show settings"""

        banner = None
        fanart = None
        poster = None
        seasons_order = None
        dvdorder = False

        if not direct_call:
            # Original + safe image handling
            show_id = self.get_query_argument("show", default=None)
            location = self.get_body_argument("location", default=None)
            any_qualities = self.get_body_arguments("anyQualities")
            best_qualities = self.get_body_arguments("bestQualities")
            season_folders = config.checkbox_to_value(self.get_body_argument("season_folders", default="False"))

            if show_id is None:
                show_id = self.get_body_argument("show")
                blacklist = self.get_body_argument("blacklist", default=None)
                whitelist = self.get_body_argument("whitelist", default=None)
                default_ep_status = self.get_body_argument("defaultEpStatus", default=None)
                dvdorder = config.checkbox_to_value(self.get_body_argument("dvdorder", default="False"))
                seasons_order = self.get_body_argument("seasons_order", default=None)
                exceptions_list = self.get_body_argument("exceptions_list", default=None)
                rls_ignore_words = self.get_body_argument("rls_ignore_words", default=None)
                rls_prefer_words = self.get_body_argument("rls_prefer_words", default=None)
                rls_require_words = self.get_body_argument("rls_require_words", default=None)
                paused = config.checkbox_to_value(self.get_body_argument("paused", default="False"))
                air_by_date = config.checkbox_to_value(self.get_body_argument("air_by_date", default="False"))
                scene = config.checkbox_to_value(self.get_body_argument("scene", default="False"))
                sports = config.checkbox_to_value(self.get_body_argument("sports", default="False"))
                anime = self.get_body_argument("anime", default=None)
                subtitles = config.checkbox_to_value(self.get_body_argument("subtitles", default="False"))

            # === IMAGE UPLOAD SUPPORT ===
            banner = self.get_body_argument("banner", default=None)
            fanart = self.get_body_argument("fanart", default=None)
            poster = self.get_body_argument("poster", default=None)

            if "banner" in self.request.files:
                banner = self.request.files["banner"][0].get("body")
            if "fanart" in self.request.files:
                fanart = self.request.files["fanart"][0].get("body")
            if "poster" in self.request.files:
                poster = self.request.files["poster"][0].get("body")

        else:
            show_id = self.current_show
            location = self.new_show_dir
            any_qualities = self.any_qualities
            best_qualities = self.best_qualities
            exceptions_list = self.exceptions_list
            default_ep_status = self.new_default_ep_status
            season_folders = self.new_season_folders
            paused = self.new_paused
            sports = self.new_sports
            subtitles = self.new_subtitles
            rls_ignore_words = self.new_ignore_words
            rls_prefer_words = self.new_prefer_words
            rls_require_words = self.new_require_words
            anime = self.new_anime
            scene = self.new_scene
            air_by_date = self.new_air_by_date

        anidb_failed = False

        error, show_obj = Show.validate_indexer_id(show_id)
        if error:
            if direct_call:
                return [error]

            return self._genericMessage(_("Error"), error)

        if not show_obj:
            error_string = _("Unable to find the specified show") + f": {show_id}"
            if direct_call:
                return [error_string]

            return self._genericMessage(_("Error"), error_string)

        show_obj.exceptions = sickchill.show.scene_exceptions.get_all_scene_exceptions(show_obj.indexerid)

        main_db_con = db.DBConnection()
        seasonResults = main_db_con.select(
            "SELECT DISTINCT season FROM tv_episodes WHERE showid = ? AND season IS NOT NULL ORDER BY season DESC", [show_obj.indexerid]
        )

        if not (location or any_qualities or best_qualities or season_folders):
            t = PageTemplate(rh=self, filename="editShow.html")
            groups = []
            whitelist = []
            blacklist = []

            if show_obj.is_anime:
                whitelist = show_obj.release_groups.whitelist
                blacklist = show_obj.release_groups.blacklist

                if helpers.set_up_anidb_connection() and not anidb_failed:
                    try:
                        anime = adba.Anime(settings.ADBA_CONNECTION, name=show_obj.name, cache_dir=Path(settings.CACHE_DIR))
                        groups = anime.get_groups()
                    except Exception as error:
                        ui.notifications.error(_("Unable to retrieve Fansub Groups from AniDB."))
                        logger.debug(f"Unable to retrieve Fansub Groups from AniDB. Error is {error}")

            # Available TVDB season order types (cache-only on GET; warm on show update)
            season_order_types = []
            try:
                season_order_types = show_obj.idxr.series_season_types(show_obj.indexerid, use_cache=True, allow_fetch=False)
            except Exception as error:
                logger.debug(f"Could not load season order types for {show_obj.indexerid}: {error}")
            if not season_order_types:
                season_order_types = [
                    {"slug": "default", "name": "Aired Order"},
                    {"slug": "dvd", "name": "DVD Order"},
                ]

            image_stamp = int(time.time())
            return t.render(
                show=show_obj,
                scene_exceptions=show_obj.exceptions,
                seasonResults=seasonResults,
                groups=groups,
                whitelist=whitelist,
                blacklist=blacklist,
                season_order_types=season_order_types,
                poster_url=cache_busted_image_url(self.static_url, show_obj, "poster", True, image_stamp),
                banner_url=cache_busted_image_url(self.static_url, show_obj, "banner", True, image_stamp),
                fanart_url=cache_busted_image_url(self.static_url, show_obj, "fanart", True, image_stamp),
                title=_("Edit Show"),
                header=_("Edit Show"),
                controller="home",
                action="editShow",
            )

        if direct_call:
            anime = parse_anime_mode(anime, int(show_obj.anime or 0))
        else:
            anime = parse_anime_form(
                config.checkbox_to_value(anime),
                self.get_body_argument("anime_numbering", default=None),
                int(show_obj.anime or 0),
            )

        # Read from body if not already set
        if banner is None:
            banner = self.get_body_argument("banner", default=None)
        if fanart is None:
            fanart = self.get_body_argument("fanart", default=None)
        if poster is None:
            poster = self.get_body_argument("poster", default=None)
        indexer_lang = self.get_body_argument("indexerLang", default=None)
        custom_name = self.get_body_argument("custom_name", default="")
        subtitles_sc_metadata = config.checkbox_to_value(self.get_body_argument("subtitles_sc_metadata", default="False"))

        if not indexer_lang or indexer_lang not in show_obj.idxr.languages:
            indexer_lang = show_obj.lang

        # if we changed the language or season order then kick off a full update
        do_update = indexer_lang != show_obj.lang
        do_update_scene_numbering = scene != show_obj.scene or anime != show_obj.anime
        seasons_order_changed = False
        if not direct_call:
            # Prefer seasons_order select; fall back to legacy dvdorder checkbox if present
            if seasons_order is not None and str(seasons_order).strip():
                seasons_order_changed = show_obj.apply_seasons_order(seasons_order)
            elif "dvdorder" in self.request.arguments:
                seasons_order_changed = show_obj.apply_seasons_order("dvd" if dvdorder else "default")
            if seasons_order_changed:
                do_update = True

        if not any_qualities:
            any_qualities = []

        if not best_qualities:
            best_qualities = []

        if not exceptions_list:
            exceptions_list = []

        if not isinstance(any_qualities, list):
            any_qualities = [any_qualities]

        if not isinstance(best_qualities, list):
            best_qualities = [best_qualities]

        if isinstance(exceptions_list, list):
            if exceptions_list:
                exceptions_list = exceptions_list[0]
            else:
                exceptions_list = None

        # Map custom exceptions
        exceptions = {}

        if exceptions_list:
            for season in exceptions_list.split(","):
                season, shows = season.split(":")

                show_list = []

                for cur_show in shows.split("|"):
                    show_list.append({"show_name": unquote_plus(cur_show), "custom": True})

                exceptions[int(season)] = show_list

        show_obj.custom_name = custom_name

        metadata_generator = GenericMetadata()

        def get_images(image):
            """Handle both uploaded images (data URL) and remote URLs"""
            if isinstance(image, (bytes, bytearray)):
                data = bytes(image)
                return data, data

            # Upload from imageSelector (data:image;base64...)
            if isinstance(image, str) and image.startswith("data:image"):
                try:
                    header, image_data = image.split(",", 1)
                    if ";base64" not in header.lower():
                        return None, None

                    image_data = "".join(image_data.split())
                    image_data += "=" * (-len(image_data) % 4)

                    _img_data = base64.b64decode(image_data, validate=True)
                    return _img_data, _img_data

                except (ValueError, binascii.Error, TypeError) as e:
                    logger.warning(f"Failed to decode uploaded image: {e}")
                    return None, None

            # Remote URL (TheTVDB, Fanart.tv, etc.) — optional "full|thumb" pipe form from the selector.
            # TVDB/TMDB often send the same URL for both; only fetch thumb when it differs.
            # SSRF: only allowlisted public artwork hosts (same set as imageSelector.url_wrap).
            # One shared deadline for full+thumb so edit-save cannot stall the redirect.
            elif isinstance(image, str) and image.strip():
                try:
                    image_parts = image.split("|")
                    full_url = (image_parts[0] or "").strip()
                    thumb_url = (image_parts[1] if len(image_parts) > 1 else "").strip()
                    if not is_allowed_show_image_url(full_url):
                        logger.warning(f"Rejected non-allowlisted image URL for show {show_obj.indexerid}: {full_url}")
                        return None, None
                    if thumb_url and thumb_url != full_url and not is_allowed_show_image_url(thumb_url):
                        logger.warning(f"Rejected non-allowlisted thumb URL for show {show_obj.indexerid}: {thumb_url}")
                        thumb_url = ""

                    deadline = time.monotonic() + 10.0

                    def _remaining_timeout():
                        return max(0.0, deadline - time.monotonic())

                    remaining = _remaining_timeout()
                    if remaining <= 0:
                        return None, None
                    # Remaining budget is shared with streamed chunk reads inside getShowImage.
                    _img_data = getShowImage(full_url, timeout=remaining)
                    if not _img_data:
                        return None, None
                    if thumb_url and thumb_url != full_url:
                        remaining = _remaining_timeout()
                        if remaining <= 0:
                            return _img_data, _img_data
                        _thumb = getShowImage(thumb_url, timeout=remaining)
                        return _img_data, _thumb or _img_data
                    return _img_data, _img_data
                except Exception as e:  # getShowImage / CDN can raise various errors
                    logger.warning(f"Failed to fetch remote image for show {show_obj.indexerid}: {e}")
                    return None, None

            return None, None

        def _write_replaced_image(data, path):
            if not data:
                return False
            return metadata_generator._write_image(data, path, overwrite=True)

        def _replace_artwork(kind, image_value, write_targets):
            """Fetch/write one artwork kind; failures here must not skip other kinds.

            write_targets: list of (image_data_key, path) where image_data_key is 'full' or 'thumb'
            """
            try:
                img_data, img_thumb_data = get_images(image_value)
                if not img_data:
                    artwork_errors.append(_("Could not process the selected {kind} image.").format(kind=kind))
                    return
                payloads = {"full": img_data, "thumb": img_thumb_data or img_data}
                for key, path in write_targets:
                    if not _write_replaced_image(payloads[key], path):
                        # Continue other targets for this kind (e.g. thumb after full) and other kinds.
                        artwork_errors.append(_("Could not save the selected {kind} image.").format(kind=kind))
            except Exception as error:
                logger.warning(f"Error replacing {kind} for show {show_obj.indexerid}: {error}")
                artwork_errors.append(_("Error replacing {kind} artwork: {error}").format(kind=kind, error=error))

        # Artwork replace must never prevent returning to displayShow after a successful settings save.
        # Isolate each kind so one failure does not skip the others.
        artwork_errors = []
        if poster:
            _replace_artwork(
                _("poster"),
                poster,
                [
                    ("full", settings.IMAGE_CACHE.poster_path(show_obj.indexerid)),
                    ("thumb", settings.IMAGE_CACHE.poster_thumb_path(show_obj.indexerid)),
                ],
            )
        if banner:
            _replace_artwork(
                _("banner"),
                banner,
                [
                    ("full", settings.IMAGE_CACHE.banner_path(show_obj.indexerid)),
                    ("thumb", settings.IMAGE_CACHE.banner_thumb_path(show_obj.indexerid)),
                ],
            )
        if fanart:
            _replace_artwork(
                _("fanart"),
                fanart,
                [
                    ("full", settings.IMAGE_CACHE.fanart_path(show_obj.indexerid)),
                ],
            )

        # If direct_call from mass_edit_update no scene exceptions handling or blackandwhite list handling
        if not direct_call:
            with show_obj.lock:
                if anime:
                    if not show_obj.release_groups:
                        show_obj.release_groups = BlackAndWhiteList(show_obj.indexerid)

                    if whitelist:
                        shortwhitelist = short_group_names(whitelist)
                        show_obj.release_groups.set_white_keywords(shortwhitelist)
                    else:
                        show_obj.release_groups.set_white_keywords([])

                    if blacklist:
                        shortblacklist = short_group_names(blacklist)
                        show_obj.release_groups.set_black_keywords(shortblacklist)
                    else:
                        show_obj.release_groups.set_black_keywords([])

        errors = list(artwork_errors)
        with show_obj.lock:
            new_quality = Quality.combineQualities([int(q) for q in any_qualities], [int(q) for q in best_qualities])
            show_obj.quality = new_quality

            if bool(show_obj.season_folders) != season_folders:
                show_obj.season_folders = season_folders
                error, show = show_obj.refresh(force=False)
                if error:
                    errors.append(_("Unable to refresh this show: {error}").format(error=error))

            show_obj.paused = paused
            show_obj.scene = scene
            show_obj.anime = anime
            show_obj.sports = sports
            show_obj.subtitles = subtitles
            show_obj.subtitles_sc_metadata = subtitles_sc_metadata
            show_obj.air_by_date = air_by_date
            show_obj.default_ep_status = default_ep_status
            # words added to mass update so moved from direct_call to here.
            show_obj.rls_ignore_words = rls_ignore_words.strip()
            show_obj.rls_require_words = rls_require_words.strip()
            show_obj.rls_prefer_words = rls_prefer_words.strip()

            if not direct_call:
                show_obj.lang = indexer_lang
                # seasons_order / dvdorder already applied above when present
                location = self.get_body_argument("location", show_obj.get_location)

            location = os.path.normpath(location)

            old_location = os.path.normpath(show_obj.get_location)
            # if we change location clear the db of episodes, change it, write to db, and rescan
            if old_location != location:
                logger.debug(f"Changing old location {old_location} to new location {location}")
                if not (os.path.isdir(location) or settings.CREATE_MISSING_SHOW_DIRS or settings.ADD_SHOWS_WO_DIR):
                    errors.append(_("New location <tt>{location}</tt> does not exist").format(location=location))
                else:
                    # change it
                    try:
                        show_obj.location = location
                        error, show = show_obj.refresh(force=True)
                        if error:
                            errors.append(_("Unable to refresh this show: {error}").format(error=error))
                            # grab updated info from TVDB
                            # show_obj.loadEpisodesFromIndexer()
                            # rescan the episodes in the new folder
                    except NoNFOException:
                        errors.append(
                            f"The folder at <tt>{location}</tt> doesn't contain a tvshow.nfo - "
                            + "copy your files to that folder before you change the directory in SickChill."
                        )

            # save it to the DB
            show_obj.save_to_db()

        # force the update (queued; do not sleep on the web thread)
        if do_update:
            try:
                show_obj.idxr.clear_episode_cache(show_obj.indexerid)
            except Exception as error:
                logger.debug(f"clear_episode_cache failed for {show_obj.indexerid}: {error}")
            if do_update_scene_numbering:
                show_obj._pending_xem_refresh = True
            error, show = show_obj.update(force=True, front=True)
            if error:
                errors.append(_("Unable to update show: {error}").format(error=error))
        elif do_update_scene_numbering:
            # Scene/anime flag changed without a full update — still refresh XEM off-request via queued update
            show_obj._pending_xem_refresh = True
            error, show = show_obj.update(force=False, front=True)
            if error:
                errors.append(_("Unable to update show: {error}").format(error=error))

        logger.debug("Updating show exceptions")
        try:
            sickchill.show.scene_exceptions.update_custom_scene_exceptions(show_obj.indexerid, exceptions)
        except CantUpdateShowException:
            logger.debug("Error updating scene exceptions", exc_info=True)
            errors.append(_("Unable to force an update on scene exceptions of the show."))

        if direct_call:
            return errors

        if errors:
            ui.notifications.error(
                _("{num_errors:d} error{plural} while saving changes:").format(num_errors=len(errors), plural="" if len(errors) == 1 else "s"),
                "<ul>" + "\n".join([f"<li>{error}</li>" for error in errors]) + "</ul>",
            )
        elif seasons_order_changed:
            try:
                order_label = show_obj.idxr.seasons_order_label(show_obj.indexerid, show_obj.resolved_seasons_order, allow_fetch=False)
            except Exception:
                order_label = show_obj.resolved_seasons_order
            ui.notifications.message(
                _("Season order updated"),
                _("Episodes reloaded using {order}.").format(order=order_label),
            )

        return self.redirect("/home/displayShow?show=" + show_id + "&from_edit=1")

    def togglePause(self):
        show = self.get_query_argument("show")
        error, show = Show.pause(show)
        if error:
            return self._genericMessage(_("Error"), error)

        ui.notifications.message(
            _("{show_name} has been {paused_resumed}").format(show_name=show.name, paused_resumed=(_("resumed"), _("paused"))[show.paused])
        )

        return self.redirect(f"/home/displayShow?show={show.indexerid}")

    def deleteShow(self):
        show = self.get_query_argument("show")
        full = bool(try_int(self.get_query_argument("full")))

        error, show = Show.delete(show, full)
        if error:
            return self._genericMessage(_("Error"), error)

        ui.notifications.message(
            _("{show_name} has been {deleted_trashed} {was_deleted}").format(
                show_name=show.name,
                deleted_trashed=(_("deleted"), _("trashed"))[settings.TRASH_REMOVE_SHOW],
                was_deleted=(_("(media untouched)"), _("(with all related media)"))[full],
            )
        )

        # Remove show from 'RECENT SHOWS' in 'Shows' menu
        settings.SHOWS_RECENT = [x for x in settings.SHOWS_RECENT if x["indexerid"] != show.indexerid]

        # Don't redirect to the default page, so the user can confirm that the show was deleted
        return self.redirect("/home/")

    def refreshShow(self):
        show = self.get_query_argument("show")
        force = bool(try_int(self.get_query_argument("force", default="0")))

        error, show = Show.refresh(show, force, front=True)

        # This is a show validation error
        if error and not show:
            return self._genericMessage(_("Error"), error)

        # This is a refresh error
        if error:
            ui.notifications.error(_("Unable to refresh this show."), error)

        return self.redirect(f"/home/displayShow?show={show.indexerid}")

    def updateShow(self):
        show = self.get_query_argument("show")
        force = bool(try_int(self.get_query_argument("force", default="0")))

        # force the update
        error, show = Show.update(show, force, front=True)

        # This is a show validation error
        if error and not show:
            return self._genericMessage(_("Error"), error)

        if error:
            ui.notifications.error(_("Unable to update this show."), f"{error}")

        return self.redirect(f"/home/displayShow?show={show.indexerid}")

    def updateTBANames(self):
        """Queue TBA episode title refresh (V4 list) off the web thread."""
        show = self.get_query_argument("show")
        show_obj = Show.find(settings.show_list, int(show))

        if not show_obj:
            return self._genericMessage(_("Error"), _("Unable to find the specified show"))

        try:
            from sickchill.show.show_queue import ShowQueueActions

            item = settings.showQueueScheduler.action.download_tba_names(show_obj)
            if item and item.action_id in (ShowQueueActions.UPDATE, ShowQueueActions.FORCEUPDATE):
                ui.notifications.message(
                    _("Promoted"),
                    _("Promoted queued update for {show} (covers TBA episode names)").format(show=show_obj.name),
                )
            else:
                ui.notifications.message(
                    _("Queued"),
                    _("Queued TBA name update for {show}").format(show=show_obj.name),
                )
        except CantUpdateShowException as error:
            ui.notifications.error(_("Unable to queue TBA name update."), str(error))
        except Exception as error:
            logger.exception(f"Failed to queue TBA name update for {show_obj.name}: {error}")
            ui.notifications.error(
                _("Error"),
                _("Failed to queue TBA episode name update for {show}").format(show=show_obj.name),
            )

        return self.redirect(f"/home/displayShow?show={show_obj.indexerid}")

    def subtitleShow(self):
        show = self.get_query_argument("show")
        show_obj = Show.find(settings.show_list, int(show))

        if not show_obj:
            return self._genericMessage(_("Error"), _("Unable to find the specified show"))

        # search and download subtitles
        settings.showQueueScheduler.action.download_subtitles(show_obj)

        return self.redirect(f"/home/displayShow?show={show_obj.indexerid}")

    def updateKODI(self, show=None):
        show_name = None
        show_obj = None

        if show:
            show_obj = Show.find(settings.show_list, int(show))
            if show_obj:
                show_name = urllib.parse.quote_plus(show_obj.name)

        if settings.KODI_UPDATE_ONLYFIRST:
            host = settings.KODI_HOST.split(",")[0].strip()
        else:
            host = settings.KODI_HOST

        if notifiers.kodi_notifier.update_library(show_name=show_name):
            ui.notifications.message(_("Library update command sent to KODI host(s)): {kodi_hosts}").format(kodi_hosts=host))
        else:
            ui.notifications.error(_("Unable to contact one or more KODI host(s)): {kodi_hosts}").format(kodi_hosts=host))

        if show_obj:
            return self.redirect(f"/home/displayShow?show={show_obj.indexerid}")

        return self.redirect("/home/")

    def updatePLEX(self):
        if notifiers.plex_notifier.update_library() is None:
            ui.notifications.message(_("Library update command sent to Plex Media Server host: {plex_server}").format(plex_server=settings.PLEX_SERVER_HOST))
        else:
            ui.notifications.error(_("Unable to contact Plex Media Server host: {plex_server}").format(plex_server=settings.PLEX_SERVER_HOST))
        return self.redirect("/home/")

    def updateEMBY(self, show=None):
        show_obj = None

        if show:
            show_obj = Show.find(settings.show_list, int(show))

        if notifiers.emby_notifier.update_library(show_obj):
            ui.notifications.message(_("Library update command sent to Emby host: {emby_host}").format(emby_host=settings.EMBY_HOST))
        else:
            ui.notifications.error(_("Unable to contact Emby host: {emby_host}").format(emby_host=settings.EMBY_HOST))

        if show_obj:
            return self.redirect(f"/home/displayShow?show={show_obj.indexerid}")

        return self.redirect("/home/")

    def updateJELLYFIN(self, show=None):
        show_obj = None

        if show:
            show_obj = Show.find(settings.show_list, int(show))

        if notifiers.jellyfin_notifier.update_library(show_obj):
            ui.notifications.message(_("Library update command sent to Jellyfin host: {jellyfin_host}").format(jellyfin_host=settings.JELLYFIN_HOST))
        else:
            ui.notifications.error(_("Unable to contact Jellyfin host: {jellyfin_host}").format(jellyfin_host=settings.JELLYFIN_HOST))

        if show_obj:
            return self.redirect(f"/home/displayShow?show={show_obj.indexerid}")

        return self.redirect("/home/")

    def setStatus(self, direct=False):
        if direct:
            show = self.to_change_show
            eps = self.to_change_eps
            status = self.get_body_argument("newStatus")
        else:
            show = self.get_body_argument("show")
            eps = self.get_body_arguments("eps[]")
            status = self.get_body_argument("status")

        if status not in statusStrings:
            err_msg = _("Invalid status")
            if direct:
                ui.notifications.error(_("Error"), err_msg)
                return json.dumps({"result": "error"})

            return self._genericMessage(_("Error"), err_msg)

        show_obj = Show.find(settings.show_list, int(show))

        if not show_obj:
            err_msg = _("Show not in show list")
            if direct:
                ui.notifications.error(_("Error"), err_msg)
                return json.dumps({"result": "error"})

            return self._genericMessage(_("Error"), err_msg)

        segments = {}
        if eps:
            trakt_data = []
            sql_l = []
            for cur_ep in eps:
                if not cur_ep:
                    logger.debug("cur_ep was empty when trying to setStatus")

                logger.debug(f"Attempting to set status of {show} episode {cur_ep} to {status}")

                # Episode ids are "season x episode". See the setStatus caller for the same split.
                ep_info = cur_ep.split("x")

                if not all(ep_info):
                    logger.debug(f"Something went wrong when trying to setStatus, {episode_num(*ep_info)}")
                    continue

                episode_object = show_obj.get_episode(ep_info[0], ep_info[1])

                if not episode_object:
                    # Skip this one episode. Returning here would drop every other change in the batch.
                    logger.warning(f"Unable to set status of {show_obj.name} episode {cur_ep}: episode couldn't be retrieved, skipping")
                    continue

                if int(status) in [WANTED, FAILED]:
                    # figure out what episodes are wanted so we can backlog them
                    if episode_object.season in segments:
                        segments[episode_object.season].append(episode_object)
                    else:
                        segments[episode_object.season] = [episode_object]

                with episode_object.lock:
                    # don't let them mess up UNAIRED episodes
                    if episode_object.status == UNAIRED:
                        logger.warning(f"Refusing to change status of {cur_ep} because it is UNAIRED")
                        continue

                    if (
                        int(status) in Quality.DOWNLOADED
                        and episode_object.status not in Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST + Quality.DOWNLOADED + [IGNORED]
                        and not os.path.isfile(episode_object.location)
                    ):
                        logger.warning(f"Refusing to change status of {cur_ep} to DOWNLOADED because it's not SNATCHED/DOWNLOADED")
                        continue

                    if (
                        int(status) == FAILED
                        and episode_object.status
                        not in Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST + Quality.DOWNLOADED + Quality.ARCHIVED
                    ):
                        logger.warning(f"Refusing to change status of {cur_ep} to FAILED because it's not SNATCHED/DOWNLOADED")
                        continue

                    if episode_object.status in Quality.DOWNLOADED + Quality.ARCHIVED and int(status) == WANTED:
                        logger.info(
                            "Removing release_name for episode as you want to set a downloaded episode back to wanted, so obviously you want it replaced"
                        )
                        episode_object.release_name = ""

                    episode_object.status = int(status)

                    # mass add to database
                    sql_l.append(episode_object.get_sql())

                    if settings.USE_TRAKT and settings.TRAKT_SYNC_WATCHLIST:
                        trakt_data.append((episode_object.season, episode_object.episode))

            if settings.USE_TRAKT and settings.TRAKT_SYNC_WATCHLIST:
                data = notifiers.trakt_notifier.trakt_episode_data_generate(trakt_data)
                if data["seasons"]:
                    upd = ""
                    if int(status) in [WANTED, FAILED]:
                        logger.debug(f"Add episodes, showid: indexerid {show_obj.indexerid}, Title {show_obj.name} to Watchlist")
                        upd = "add"
                    elif int(status) in [IGNORED, SKIPPED] + Quality.DOWNLOADED + Quality.ARCHIVED:
                        logger.debug(f"Remove episodes, showid: indexerid {show_obj.indexerid}, Title {show_obj.name} from Watchlist")
                        upd = "remove"

                    if upd:
                        notifiers.trakt_notifier.update_watchlist(show_obj, data_episode=data, update=upd)

            if sql_l:
                main_db_con = db.DBConnection()
                main_db_con.mass_action(sql_l)

        if int(status) == WANTED and not show_obj.paused:
            msg = _("Backlog was automatically started for the following seasons of <b>{show_name}</b>").format(show_name=show_obj.name)
            msg += ":<br><ul>"

            for season, segment in segments.items():
                cur_backlog_queue_item = search_queue.BacklogQueueItem(show_obj, segment)
                settings.searchQueueScheduler.action.add_item(cur_backlog_queue_item)

                msg += "<li>" + _("Season") + f" {season}</li>"
                logger.info(f"Sending backlog for {show_obj.name} season {season} because some eps were set to wanted")

            msg += "</ul>"

            if segments:
                ui.notifications.message(_("Backlog started"), msg)
        elif int(status) == WANTED and show_obj.paused:
            logger.info(f"Some episodes were set to wanted, but {show_obj.name} is paused. Not adding to Backlog until show is unpaused")

        if int(status) == FAILED:
            msg = _(f"Retrying Search was automatically started for the following season of <b>{show_obj.name}</b>")  # noqa: INT001
            msg += ":<br><ul>"

            for season, segment in segments.items():
                cur_failed_queue_item = search_queue.FailedQueueItem(show_obj, segment)
                settings.searchQueueScheduler.action.add_item(cur_failed_queue_item)

                msg += "<li>" + _("Season") + f" {season}</li>"
                logger.info(f"Retrying Search for {show_obj.name} season {season} because some eps were set to failed")

            msg += "</ul>"

            if segments:
                ui.notifications.message(_("Retry Search started"), msg)

        if direct:
            return json.dumps({"result": "success"})

        return self.redirect(f"/home/displayShow?show={show}")

    def testRename(self):
        show = self.get_query_argument("show", None)
        if not show:
            return self._genericMessage(_("Error"), _("You must specify a show"))

        show_obj = Show.find(settings.show_list, show)

        if not show_obj:
            return self._genericMessage(_("Error"), _("Show not in show list"))

        try:
            show_obj.location
        except ShowDirectoryNotFoundException:
            return self._genericMessage(_("Error"), _("Can't rename episodes when the show dir is missing."))

        show_obj.get_all_episodes(has_location=True)
        t = PageTemplate(rh=self, filename="testRename.html")
        submenu = [{"title": _("Edit"), "path": f"home/editShow?show={show_obj.indexerid}", "icon": "ui-icon ui-icon-pencil"}]

        return t.render(
            submenu=submenu,
            show=show_obj,
            title=_("Preview Rename"),
            header=_("Preview Rename"),
            controller="home",
            action="previewRename",
        )

    def doRename(self):
        show = self.get_body_argument("show", None)
        eps = self.get_body_argument("eps", None)
        if not (show and eps):
            return self._genericMessage(_("Error"), _("You must specify a show and at least one episode"))

        show_obj = Show.find(settings.show_list, int(show))
        if not show_obj:
            return self._genericMessage(_("Error"), _("Show not in show list"))

        try:
            show_obj.location
        except ShowDirectoryNotFoundException:
            return self._genericMessage(_("Error"), _("Can't rename episodes when the show dir is missing."))

        if not eps:
            return self.redirect("/home/displayShow?show=" + show)

        main_db_con = db.DBConnection()
        for cur_ep in eps.split("|"):
            ep_info = cur_ep.split("x")

            # this is probably the worst possible way to deal with double eps, but I've kinda painted myself into a corner here with this stupid database
            ep_result = main_db_con.select("SELECT location FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?", [show, ep_info[0], ep_info[1]])
            if not ep_result:
                logger.warning(f"Unable to find an episode for {show}: {cur_ep} , skipping")
                continue
            related_eps_result = main_db_con.select(
                # Rows without a season number are invalid; the startup sanity check reports them.
                "SELECT season, episode FROM tv_episodes WHERE location = ? AND episode != ? AND season IS NOT NULL",
                [ep_result[0]["location"], ep_info[1]],
            )

            root_ep_obj = show_obj.get_episode(ep_info[0], ep_info[1])
            root_ep_obj.related_episodes = []

            for cur_related_ep in related_eps_result:
                related_ep_obj = show_obj.get_episode(cur_related_ep["season"], cur_related_ep["episode"])
                if related_ep_obj and related_ep_obj not in root_ep_obj.related_episodes:
                    root_ep_obj.related_episodes.append(related_ep_obj)

            root_ep_obj.rename()

        return self.redirect("/home/displayShow?show=" + show)

    def manual_search_show_releases(self):
        show = self.get_query_argument("show")
        season = self.get_query_argument("season")
        episode = self.get_query_argument("episode", None)

        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")

        cache_db_con = db.DBConnection("cache.db", row_type="dict")

        if episode is not None:
            results = cache_db_con.select(
                "SELECT * FROM results WHERE indexerid = ? AND season = ? AND episodes LIKE ? AND status != ? ORDER BY seeders DESC",
                [show, season, f"%|{episode}|%", FAILED],
            )
        else:
            show_object: TVShow = Show.find(settings.show_list, show)
            episodes_sql = "|".join([str(ep.season) for ep in show_object.get_all_episodes(season=season) if ep.season > 0])
            results = cache_db_con.select(
                "SELECT * FROM results WHERE indexerid = ? AND season = ? AND episodes LIKE ? AND status != ? ORDER BY seeders DESC",
                [show, season, f"%{episodes_sql}%", FAILED],
            )

        for result in results:
            episodes_list = [int(ep) for ep in result["episodes"].split("|") if ep]
            if len(episodes_list) > 1:
                result["ep_string"] = f"S{result['season']:02}E{min(episodes_list)}-{max(episodes_list)}"
            else:
                result["ep_string"] = episode_num(result["season"], episodes_list[0])

        # TODO: If no cache results do a search on indexers and post back to this method.

        t = PageTemplate(rh=self, filename="manual_search_show_releases.html")
        submenu = [{"title": _("Edit"), "path": f"home/editShow?show={show}", "icon": "fa fa-pencil"}]
        return t.render(
            submenu=submenu,
            title=_("Manual Snatch"),
            header=_("Manual Snatch"),
            controller="home",
            action="manual_search_show_releases",
            results=results,
        )

    def manual_snatch_show_release(self):
        url = self.get_body_argument("url")
        show = self.get_body_argument("show")

        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
        self.set_header("Content-Type", "application/json")

        cache_db_con = db.DBConnection("cache.db", row_type="dict")
        result = cache_db_con.select_one("SELECT * FROM results WHERE url = ?", [url])
        if result:
            provider = sickchill.providers.getProviderClass(result.get("provider"))
            if provider.provider_type == GenericProvider.TORRENT:
                result = result_classes.TorrentSearchResult.make_result(result)
            elif provider.provider_type == GenericProvider.NZB:
                result = result_classes.NZBSearchResult.make_result(result)
            elif provider.provider_type == GenericProvider.NZBDATA:
                result = result_classes.NZBDataSearchResult.make_result(result)
            else:
                result = json.dumps({"result": "failure", "message": _("Result provider not found, cannot determine type")})
        else:
            result = json.dumps({"result": "failure", "message": _("Result not found in the cache")})

        if isinstance(result, str):
            sickchill.logger.info(_("Could not snatch manually selected result: {result}").format(result=result))
        elif isinstance(result, result_classes.SearchResult):
            sickchill.search.search.snatch_episode(result, SNATCHED_BEST)

        return self.redirect("/home/displayShow?show=" + show)

    def searchEpisode(self):
        show = self.get_query_argument("show", None)
        season = self.get_query_argument("season", None)
        episode = self.get_query_argument("episode", None)
        down_cur_quality = int(self.get_query_argument("downCurQuality", str(0)))
        # retrieve the episode object and fail if we can't get one
        episode_object, error_msg = self._getEpisode(show, season, episode)
        if error_msg or not episode_object:
            return json.dumps({"result": "failure", "errorMessage": error_msg})

        search_q = settings.searchQueueScheduler.action
        # make a queue item for it and put it on the queue (front among USER/HIGH clicks)
        ep_queue_item = search_queue.ManualSearchQueueItem(episode_object.show, episode_object, bool(down_cur_quality))
        added = search_q.add_item(ep_queue_item, front=True)
        if added is None:
            return json.dumps({"result": "failure", "errorMessage": _("Episode search already queued")})

        current = search_q.currentItem
        queued = current is not None and current is not ep_queue_item
        payload = {
            "result": "success",
            "queued": queued,
            "blocked_by": search_q.queue_head_kind() if queued else None,
            "queue_length": search_q.queue_length(),
        }
        return json.dumps(payload)

    # ## Returns the current ep_queue_item status for the current viewed show.
    # Possible status: Downloaded, Snatched, etc...
    # Returns {'show': 279530, 'episodes' : ['episode' : 6, 'season' : 1, 'searchstatus' : 'queued', 'status' : 'running', 'quality': '4013']
    def getManualSearchStatus(self):
        show = self.get_query_argument("show", None)

        def getEpisodes(search_thread, search_status):
            results = []
            show_obj = Show.find(settings.show_list, int(search_thread.show.indexerid))

            if not show_obj:
                logger.warning(f"No Show Object found for show with indexerID: {search_thread.show.indexerid}")
                return results

            def relative_ep_location(ep_loc, show_loc):
                """Returns the relative location compared to the show's location"""
                if ep_loc and show_loc and ep_loc.lower().startswith(show_loc.lower()):
                    return ep_loc[len(show_loc) + 1 :]

                return ep_loc

            if isinstance(search_thread, sickchill.search.search_queue.ManualSearchQueueItem):
                results.append(
                    {
                        "show": search_thread.show.indexerid,
                        "episode": search_thread.segment.episode,
                        "episodeindexid": search_thread.segment.indexerid,
                        "season": search_thread.segment.season,
                        "searchstatus": search_status,
                        "status": statusStrings[search_thread.segment.status],
                        "quality": self.getQualityClass(search_thread.segment),
                        "overview": Overview.overviewStrings[show_obj.get_overview(search_thread.segment.status)],
                        "location": relative_ep_location(search_thread.segment.location, show_obj.get_location),
                        "size": pretty_file_size(search_thread.segment.file_size) if search_thread.segment.file_size else "",
                    }
                )
            else:
                for episode_object in search_thread.segment:
                    results.append(
                        {
                            "show": episode_object.show.indexerid,
                            "episode": episode_object.episode,
                            "episodeindexid": episode_object.indexerid,
                            "season": episode_object.season,
                            "searchstatus": search_status,
                            "status": statusStrings[episode_object.status],
                            "quality": self.getQualityClass(episode_object),
                            "overview": Overview.overviewStrings[show_obj.get_overview(episode_object.status)],
                            "location": relative_ep_location(episode_object.location, show_obj.get_location),
                            "size": pretty_file_size(episode_object.file_size) if episode_object.file_size else "",
                        }
                    )

            return results

        episodes = []
        search_q = settings.searchQueueScheduler.action
        blocked_by = search_q.queue_head_kind()

        # Queued Searches
        searchstatus = "Queued"
        for searchThread in search_q.get_all_ep_from_queue(show):
            for ep in getEpisodes(searchThread, searchstatus):
                if blocked_by and blocked_by != "manual":
                    ep["blocked_by"] = blocked_by
                episodes.append(ep)

        # Running Searches
        searchstatus = "Searching"
        if search_q.is_manualsearch_in_progress():
            searchThread = search_q.currentItem

            if searchThread.success:
                searchstatus = "Finished"

            episodes += getEpisodes(searchThread, searchstatus)

        # Finished Searches
        searchstatus = "Finished"
        for searchThread in sickchill.search.search_queue.MANUAL_SEARCH_HISTORY:
            if show and str(searchThread.show.indexerid) != show:
                continue

            if isinstance(searchThread, sickchill.search.search_queue.ManualSearchQueueItem):
                if not any(row["episodeindexid"] == searchThread.segment.indexerid for row in episodes):
                    episodes += getEpisodes(searchThread, searchstatus)
            else:
                # Failed/retry items: segment is a list of episodes — skip if any are already listed.
                segment_ids = {ep.indexerid for ep in searchThread.segment}
                if segment_ids.isdisjoint(row["episodeindexid"] for row in episodes):
                    episodes += getEpisodes(searchThread, searchstatus)

        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
        self.set_header("Content-Type", "application/json")
        return json.dumps({"episodes": episodes})

    @staticmethod
    def getQualityClass(episode_object):
        # return the correct json value

        # Find the quality class for the episode
        ep_status_, ep_quality = Quality.splitCompositeStatus(episode_object.status)
        if ep_quality in Quality.cssClassStrings:
            quality_class = Quality.cssClassStrings[ep_quality]
        else:
            quality_class = Quality.cssClassStrings[Quality.UNKNOWN]

        return quality_class

    def searchEpisodeSubtitles(self):
        show = self.get_query_argument("show", None)
        season = self.get_query_argument("season", None)
        episode = self.get_query_argument("episode", None)
        # retrieve the episode object and fail if we can't get one
        episode_object, error_msg = self._getEpisode(show, season, episode)
        if error_msg or not episode_object:
            return json.dumps({"result": "failure", "errorMessage": error_msg})

        search_q = settings.searchQueueScheduler.action
        item = search_queue.SubtitleEpisodeQueueItem(episode_object.show, episode_object)
        added = search_q.add_item(item, front=True)
        if added is None:
            return json.dumps({"result": "failure", "errorMessage": _("Subtitle search already queued")})

        # added may be a new item, a promoted queued item, or the already-running currentItem
        current = search_q.currentItem
        queued = current is not None and current is not added
        already_running = added is current
        message = _("Subtitle search already in progress") if already_running else _("Subtitle search queued")
        return json.dumps(
            {
                "result": "success",
                "message": message,
                "queued": queued,
                "blocked_by": search_q.queue_head_kind() if queued else None,
                "subtitles": ",".join(episode_object.subtitles or []),
            }
        )

    def playOnKodi(self):
        show = self.get_query_argument("show", None)
        season = self.get_query_argument("season", None)
        episode = self.get_query_argument("episode", None)
        host = self.get_query_argument("host", None)
        episode_object, error_msg = self._getEpisode(show, season, episode)
        if error_msg or not episode_object:
            print("error")
            return json.dumps({"result": "failure", "errorMessage": error_msg})

        sickchill.notifiers.kodi_notifier.play_episode(episode_object, host)
        return json.dumps({"result": "success"})

    def retrySearchSubtitles(self):
        show = self.get_query_argument("show", None)
        season = self.get_query_argument("season", None)
        episode = self.get_query_argument("episode", None)
        lang = self.get_query_argument("lang", None)
        # retrieve the episode object and fail if we can't get one
        episode_object, error_msg = self._getEpisode(show, season, episode)
        if error_msg or not episode_object:
            return json.dumps({"result": "failure", "errorMessage": error_msg})

        search_q = settings.searchQueueScheduler.action
        item = search_queue.SubtitleEpisodeQueueItem(episode_object.show, episode_object, force_lang=lang)
        added = search_q.add_item(item, front=True)
        if added is None:
            return json.dumps({"result": "failure", "errorMessage": _("Subtitle search already queued")})

        current = search_q.currentItem
        queued = current is not None and current is not added
        already_running = added is current
        message = _("Subtitle search already in progress") if already_running else _("Subtitle search queued")
        return json.dumps(
            {
                "result": "success",
                "message": message,
                "queued": queued,
                "blocked_by": search_q.queue_head_kind() if queued else None,
                "subtitles": ",".join(episode_object.subtitles or []),
            }
        )

    def setSceneNumbering(self, show, indexer, forSeason=None, forEpisode=None, forAbsolute=None, sceneSeason=None, sceneEpisode=None, sceneAbsolute=None):
        # sanitize:
        if forSeason in ("null", ""):
            forSeason = None
        if forEpisode in ("null", ""):
            forEpisode = None
        if forAbsolute in ("null", ""):
            forAbsolute = None
        if sceneSeason in ("null", ""):
            sceneSeason = None
        if sceneEpisode in ("null", ""):
            sceneEpisode = None
        if sceneAbsolute in ("null", ""):
            sceneAbsolute = None

        show_obj = Show.find(settings.show_list, int(show))

        if show_obj.is_anime:
            result = {
                "success": True,
                "forAbsolute": forAbsolute,
            }
        else:
            result = {
                "success": True,
                "forSeason": forSeason,
                "forEpisode": forEpisode,
            }

        # retrieve the episode object and fail if we can't get one
        if show_obj.is_anime:
            episode_object, error_msg = self._getEpisode(show, absolute=forAbsolute)
        else:
            episode_object, error_msg = self._getEpisode(show, forSeason, forEpisode)

        if error_msg or not episode_object:
            result["success"] = False
            result["errorMessage"] = error_msg
        elif show_obj.is_anime:
            logger.debug(f"setAbsoluteSceneNumbering for {show} from {forAbsolute} to {sceneAbsolute}")

            show = int(show)
            indexer = int(indexer)
            forAbsolute = int(forAbsolute)
            if sceneAbsolute is not None:
                sceneAbsolute = int(sceneAbsolute)

            set_scene_numbering(show, indexer, absolute_number=forAbsolute, sceneAbsolute=sceneAbsolute)
        else:
            logger.debug(f"setEpisodeSceneNumbering for {show} from {episode_num(forSeason, forEpisode)} to {episode_num(sceneSeason, sceneEpisode)}")

            show = int(show)
            indexer = int(indexer)
            forSeason = int(forSeason)
            forEpisode = int(forEpisode)
            if sceneSeason is not None:
                sceneSeason = int(sceneSeason)
            if sceneEpisode is not None:
                sceneEpisode = int(sceneEpisode)

            set_scene_numbering(show, indexer, season=forSeason, episode=forEpisode, sceneSeason=sceneSeason, sceneEpisode=sceneEpisode)

        if show_obj.is_anime:
            sn = get_scene_absolute_numbering(show, indexer, forAbsolute)
            if sn:
                result["sceneAbsolute"] = sn
            else:
                result["sceneAbsolute"] = None
        else:
            sn = get_scene_numbering(show, indexer, forSeason, forEpisode)
            if sn:
                (result["sceneSeason"], result["sceneEpisode"]) = sn
            else:
                (result["sceneSeason"], result["sceneEpisode"]) = (None, None)

        return json.dumps(result)

    def retryEpisode(self):
        show = self.get_query_argument("show", None)
        season = self.get_query_argument("season", None)
        episode = self.get_query_argument("episode", None)
        down_cur_quality = int(self.get_query_argument("downCurQuality", str(0)))
        # retrieve the episode object and fail if we can't get one
        episode_object, error_msg = self._getEpisode(show, season, episode)
        if error_msg or not episode_object:
            return json.dumps({"result": "failure", "errorMessage": error_msg})

        search_q = settings.searchQueueScheduler.action
        ep_queue_item = search_queue.FailedQueueItem(episode_object.show, [episode_object], bool(down_cur_quality))
        added = search_q.add_item(ep_queue_item, front=True)
        if added is None:
            return json.dumps({"result": "failure", "errorMessage": _("Episode search already queued")})

        current = search_q.currentItem
        queued = current is not None and current is not ep_queue_item
        return json.dumps(
            {
                "result": "success",
                "queued": queued,
                "blocked_by": search_q.queue_head_kind() if queued else None,
                "queue_length": search_q.queue_length(),
            }
        )

    @staticmethod
    def fetch_releasegroups(show_name):
        logger.info(f"ReleaseGroups: {show_name}")
        if helpers.set_up_anidb_connection():
            try:
                anime = adba.Anime(settings.ADBA_CONNECTION, name=show_name, cache_dir=Path(settings.CACHE_DIR))
                groups = anime.get_groups()
                logger.info(f"ReleaseGroups: {groups}")
                return json.dumps({"result": "success", "groups": groups})
            except AttributeError as error:
                logger.debug(f"Unable to get ReleaseGroups: {error}", exc_info=True)

        return json.dumps({"result": "failure"})
