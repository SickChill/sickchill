import json
import ntpath
import os
import posixpath

from sickchill import db, logger, settings
from sickchill.common import SNATCHED, Overview, Quality
from sickchill.helper import episode_num, try_int, ui
from sickchill.search.searchBacklog import quality_airdate_allowed
from sickchill.show import subtitles as subtitle_module
from sickchill.show.Show import Show
from sickchill.views.common import PageTemplate
from sickchill.views.home import Home, WebRoot
from sickchill.views.routes import Route


def show_qual_snatched(show):
    """Preferred qualities for a show, used to decide whether snatched rows belong on the overview."""
    return Quality.splitQuality(show.quality)[1]


def collect_backlog_overview(shows, connection):
    """Collect wanted and quality-backlog episodes for the overview, including paused shows.

    Header totals count unpaused shows only. The page toggles decide whether quality
    rows and paused shows are visible. Downloaded episodes below final quality stay
    QUAL so the viewer can still show upgradeable episodes when missing-only is on.
    """
    show_counts = {}
    show_categories = {}
    show_sql_results = {}
    rows_by_show = {current_show.indexerid: [] for current_show in shows}

    show_ids = [current_show.indexerid for current_show in shows]
    for chunk in db.iter_bind_chunks(show_ids):
        placeholders = ",".join(["?"] * len(chunk))
        for row in connection.select(
            # Rows without a season or episode number are invalid; the startup sanity check reports them.
            "SELECT showid, status, season, episode, name, airdate FROM tv_episodes WHERE tv_episodes.season IS NOT NULL "
            f"AND tv_episodes.episode IS NOT NULL AND tv_episodes.showid IN ({placeholders}) ORDER BY tv_episodes.showid, tv_episodes.season DESC, tv_episodes.episode DESC",
            chunk,
        ):
            rows_by_show.setdefault(row["showid"], []).append(row)

    for current_show in shows:
        episode_counts = {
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

        sql_results = rows_by_show.get(current_show.indexerid, [])

        for result in sql_results:
            cur_ep_cat = current_show.get_overview(result["status"])
            if cur_ep_cat in (Overview.QUAL, Overview.SNATCHED, Overview.SNATCHED_PROPER, Overview.SNATCHED_BEST) and not quality_airdate_allowed(
                result["airdate"]
            ):
                continue
            if cur_ep_cat:
                episode_categories["{ep}".format(ep=episode_num(result["season"], result["episode"]))] = cur_ep_cat
                episode_counts[cur_ep_cat] += 1

        show_counts[current_show.indexerid] = episode_counts
        show_categories[current_show.indexerid] = episode_categories
        show_sql_results[current_show.indexerid] = sql_results

    total_wanted = total_qual = total_qual_snatched = 0
    backlog_shows = sorted(
        [
            show
            for show in shows
            if (
                show_counts[show.indexerid][Overview.QUAL]
                or show_counts[show.indexerid][Overview.WANTED]
                or (0, show_counts[show.indexerid][Overview.SNATCHED])[len(show_qual_snatched(show)) > 0]
            )
        ],
        key=lambda show: show.sort_name,
    )
    for current_show in backlog_shows:
        if current_show.paused:
            continue
        total_wanted += show_counts[current_show.indexerid][Overview.WANTED]
        total_qual += show_counts[current_show.indexerid][Overview.QUAL]
        if show_qual_snatched(current_show):
            total_qual_snatched += show_counts[current_show.indexerid][Overview.SNATCHED]

    return {
        "show_counts": show_counts,
        "show_categories": show_categories,
        "show_sql_results": show_sql_results,
        "backlog_shows": backlog_shows,
        "total_wanted": total_wanted,
        "total_qual": total_qual,
        "total_qual_snatched": total_qual_snatched,
    }


def _select_limited(connection, query, limit):
    if str(limit) == "0":
        return connection.select(query)
    return connection.select(query + " LIMIT ?", [limit])


def _failed_download_rows(connection, limit):
    """Failed release names, then dead download URLs, each clipped by the page limit."""
    failed_rows = _select_limited(connection, "SELECT * FROM failed", limit)
    if not connection.has_table("dead_urls"):
        return failed_rows, []
    return failed_rows, _select_limited(connection, "SELECT * FROM dead_urls", limit)


def _clear_failed_downloads(connection, releases, urls):
    for release in releases or []:
        connection.action("DELETE FROM failed WHERE failed.release = ?", [release])
    if not urls or not connection.has_table("dead_urls"):
        return
    for url in urls:
        if url:
            connection.action("DELETE FROM dead_urls WHERE url = ?", [url])


@Route("/manage(/?.*)", name="manage:main")
class Manage(Home, WebRoot):
    """
    Handle manage-section pages and actions.

    This controller renders the mass update, episode status, missing subtitle,
    backlog, mass edit, and failed downloads management views. It also handles
    form submissions that queue show updates, refreshes, renames, subtitle
    downloads, metadata actions, deletions, and bulk episode status changes.
    """

    def __init__(self, backend, back2=None):
        """
        Initialize the manage controller.
        """
        super().__init__(backend, back2)
        self.to_change_show = None
        self.to_change_eps = None

    def index(self):
        """
        Render the mass update landing page.
        """
        t = PageTemplate(rh=self, filename="manage.html")
        return t.render(
            title=_("Mass Update"),
            header=_("Mass Update"),
            topmenu="manage",
            controller="manage",
            action="index",
        )

    @staticmethod
    def showEpisodeStatuses(indexer_id, whichStatus):
        """
        Retrieve episode statuses for a given show and status filter.

        :param indexer_id: The indexer ID of the show.
        :param whichStatus: The status filter for episodes.
        :return: JSON-formatted episode status data.
        """
        status_list = [int(whichStatus)]
        if status_list[0] == SNATCHED:
            status_list = Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST

        main_db_con = db.DBConnection()
        cur_show_results = main_db_con.select(
            # Rows without an episode number are invalid; the startup sanity check reports them.
            "SELECT season, episode, name FROM tv_episodes WHERE showid = ? AND season != 0 AND episode IS NOT NULL AND status IN ({0})".format(
                ",".join(["?"] * len(status_list))
            ),
            [int(indexer_id)] + status_list,
        )

        result = {}
        for cur_result in cur_show_results:
            cur_season = int(cur_result["season"])
            cur_episode = int(cur_result["episode"])

            if cur_season not in result:
                result[cur_season] = {}

            result[cur_season][cur_episode] = cur_result["name"]

        return json.dumps(result)

    def episodeStatuses(self):
        """
        Render the episode status overview page.

        When a status is selected, this builds per-show episode counts for all
        matching episodes. Without a selected status, it renders the selection
        form only.
        """
        which_status = self.get_query_argument("whichStatus", None)
        if which_status:
            status_list = [int(which_status)]
            if status_list[0] == SNATCHED:
                status_list = Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST
        else:
            status_list = []

        t = PageTemplate(rh=self, filename="manage_episodeStatuses.html")

        # if we have no status then this is as far as we need to go
        if not status_list:
            return t.render(
                title=_("Episode Overview"),
                header=_("Episode Overview"),
                topmenu="manage",
                show_names=None,
                whichStatus=which_status,
                ep_counts=None,
                sorted_show_ids=None,
                controller="manage",
                action="episodeStatuses",
            )

        main_db_con = db.DBConnection()
        status_results = main_db_con.select(
            # Rows without an episode number are invalid; the startup sanity check reports them.
            "SELECT show_name, tv_shows.indexer_id AS indexer_id FROM tv_episodes, tv_shows WHERE tv_episodes.status IN ({0}) AND season != 0 AND "
            "tv_episodes.episode IS NOT NULL AND tv_episodes.showid = tv_shows.indexer_id ORDER BY show_name".format(",".join(["?"] * len(status_list))),
            status_list,
        )

        ep_counts = {}
        show_names = {}
        sorted_show_ids = []
        for cur_status_result in status_results:
            cur_indexer_id = int(cur_status_result["indexer_id"])
            if cur_indexer_id not in ep_counts:
                ep_counts[cur_indexer_id] = 1
            else:
                ep_counts[cur_indexer_id] += 1

            show_names[cur_indexer_id] = cur_status_result["show_name"]
            if cur_indexer_id not in sorted_show_ids:
                sorted_show_ids.append(cur_indexer_id)

        return t.render(
            title=_("Episode Overview"),
            header=_("Episode Overview"),
            topmenu="manage",
            whichStatus=which_status,
            show_names=show_names,
            ep_counts=ep_counts,
            sorted_show_ids=sorted_show_ids,
            controller="manage",
            action="episodeStatuses",
        )

    def changeEpisodeStatuses(self):
        """
        Change selected episodes from one status to another.

        Selected episodes are collected from submitted checkbox arguments. A
        submitted `all` marker expands to all matching episodes for that show.
        """
        old_status = self.get_body_argument("oldStatus")
        new_status = self.get_body_argument("newStatus")  # noqa F841
        status_list = [int(old_status)]
        if status_list[0] == SNATCHED:
            status_list = Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST

        to_change = {}
        self.to_change_show = []
        self.to_change_eps = []

        # make a list of all shows and their associated args
        for arg in self.request.body_arguments:
            if "-" not in arg:
                continue
            try:
                indexer_id, what = arg.split("-", 1)
            except ValueError:
                continue

            # we don't care about unchecked checkboxes
            if self.get_body_argument(arg, default=None) != "on":
                continue

            if indexer_id not in to_change:
                to_change[indexer_id] = []

            to_change[indexer_id].append(what)

        main_db_con = db.DBConnection()
        for cur_indexer_id in to_change:
            self.to_change_show = cur_indexer_id
            # get a list of all the eps we want to change if they just said "all"
            if "all" in to_change[cur_indexer_id]:
                all_eps_results = main_db_con.select(
                    # Rows without an episode number are invalid; the startup sanity check reports them.
                    "SELECT season, episode FROM tv_episodes WHERE status IN ({0}) AND season != 0 AND episode IS NOT NULL AND showid = ?".format(
                        ",".join(["?"] * len(status_list))
                    ),
                    status_list + [cur_indexer_id],
                )
                all_eps = [str(x["season"]) + "x" + str(x["episode"]) for x in all_eps_results]
                self.to_change_eps = all_eps
            else:
                self.to_change_eps = to_change[cur_indexer_id]

            self.setStatus(direct=True)

        return self.redirect("/manage/episodeStatuses/")

    @staticmethod
    def showSubtitleMissed(indexer_id, whichSubs):
        """
        Return missing-subtitle episode rows for a show.

        Used by the missing subtitles management page to lazily expand a show
        and fetch episodes that still need the requested subtitle language.

        :param indexer_id: Show identifier.
        :param whichSubs: Subtitle language code, or `all` for all wanted languages.
        :return: JSON mapping seasons and episodes to episode names and subtitles.
        """
        main_db_con = db.DBConnection()
        cur_show_results = main_db_con.select(
            # Rows without a season or episode number are invalid; the startup sanity check reports them.
            "SELECT season, episode, name, subtitles FROM tv_episodes WHERE showid = ? {0} AND (status LIKE '%4' OR status LIKE '%6') and "
            "location != '' AND season IS NOT NULL AND episode IS NOT NULL".format(("AND season != 0 ", "")[settings.SUBTITLES_INCLUDE_SPECIALS]),
            [int(indexer_id)],
        )
        result = {}
        for cur_result in cur_show_results:
            if whichSubs == "all":
                if not frozenset(subtitle_module.wanted_languages()).difference(cur_result["subtitles"].split(",")):
                    continue
            elif whichSubs in cur_result["subtitles"]:
                continue

            cur_season = int(cur_result["season"])
            cur_episode = int(cur_result["episode"])

            if cur_season not in result:
                result[cur_season] = {}

            if cur_episode not in result[cur_season]:
                result[cur_season][cur_episode] = {}

            result[cur_season][cur_episode]["name"] = cur_result["name"]

            result[cur_season][cur_episode]["subtitles"] = cur_result["subtitles"]

        return json.dumps(result)

    def subtitleMissed(self):
        """
        Render the missing subtitles management page.
        When a subtitle language is selected, this builds per-show counts for
        episodes missing that language. Without a selected language, it renders
        the selection form only.
        """
        which_subs = self.get_query_argument("whichSubs", None)
        t = PageTemplate(rh=self, filename="manage_subtitleMissed.html")

        if not which_subs:
            return t.render(
                whichSubs=which_subs,
                title=_("Episode Overview"),
                header=_("Episode Overview"),
                topmenu="manage",
                show_names=None,
                ep_counts=None,
                sorted_show_ids=None,
                controller="manage",
                action="subtitleMissed",
            )

        main_db_con = db.DBConnection()
        status_results = main_db_con.select(
            "SELECT show_name, tv_shows.indexer_id as indexer_id, tv_episodes.subtitles subtitles "
            + "FROM tv_episodes, tv_shows "
            + "WHERE tv_shows.subtitles = 1 AND (tv_episodes.status LIKE '%4' OR tv_episodes.status LIKE '%6') AND tv_episodes.season != 0 "
            # Rows without an episode number are invalid; the startup sanity check reports them.
            + "AND tv_episodes.episode IS NOT NULL AND tv_episodes.location != '' AND tv_episodes.showid = tv_shows.indexer_id ORDER BY show_name"
        )

        ep_counts = {}
        show_names = {}
        sorted_show_ids = []
        for cur_status_result in status_results:
            if which_subs == "all":
                if not frozenset(subtitle_module.wanted_languages()).difference(cur_status_result["subtitles"].split(",")):
                    continue
            elif which_subs in cur_status_result["subtitles"]:
                continue

            cur_indexer_id = int(cur_status_result["indexer_id"])
            if cur_indexer_id not in ep_counts:
                ep_counts[cur_indexer_id] = 1
            else:
                ep_counts[cur_indexer_id] += 1

            show_names[cur_indexer_id] = cur_status_result["show_name"]
            if cur_indexer_id not in sorted_show_ids:
                sorted_show_ids.append(cur_indexer_id)

        return t.render(
            whichSubs=which_subs,
            show_names=show_names,
            ep_counts=ep_counts,
            sorted_show_ids=sorted_show_ids,
            title=_("Missing Subtitles"),
            header=_("Missing Subtitles"),
            topmenu="manage",
            controller="manage",
            action="subtitleMissed",
        )

    def downloadSubtitleMissed(self):
        """
        Queue subtitle downloads for selected missing-subtitle episodes.

        Form fields are named ``{indexer_id}-{season}x{episode}`` (or ``…-all``) with value ``on``.
        """
        to_download = {}

        # make a list of all shows and their associated args
        for arg in self.request.body_arguments:
            if "-" not in arg:
                continue
            try:
                indexer_id, what = arg.split("-", 1)
            except ValueError:
                continue

            # we don't care about unchecked checkboxes
            if self.get_body_argument(arg, default=None) != "on":
                continue

            if indexer_id not in to_download:
                to_download[indexer_id] = []

            to_download[indexer_id].append(what)

        for cur_indexer_id in to_download:
            # get a list of all the eps we want to download subtitles if they just said "all"
            if "all" in to_download[cur_indexer_id]:
                main_db_con = db.DBConnection()
                all_eps_results = main_db_con.select(
                    # Rows without a season or episode number are invalid; the startup sanity check reports them.
                    "SELECT season, episode FROM tv_episodes WHERE (status LIKE '%4' OR status LIKE '%6') {0} AND showid = ? AND location != '' "
                    "AND season IS NOT NULL AND episode IS NOT NULL".format(("AND season != 0 ", "")[settings.SUBTITLES_INCLUDE_SPECIALS]),
                    [cur_indexer_id],
                )
                to_download[cur_indexer_id] = [str(x["season"]) + "x" + str(x["episode"]) for x in all_eps_results]

            for epResult in to_download[cur_indexer_id]:
                season, episode = epResult.split("x")

                show = Show.find(settings.show_list, int(cur_indexer_id))
                episode_object = show.get_episode(season, episode)
                if episode_object:
                    episode_object.download_subtitles()

        return self.redirect("/manage/subtitleMissed/")

    def backlogShow(self):
        """
        Queue a show for backlog processing.
        The target show is read from the `indexer_id` query argument.
        :param args: Unused positional arguments.
        :param kwargs: Keyword arguments mapping show identifiers to subtitle languages.
        :return: None
        """
        show = self.get_query_argument("indexer_id")
        show_object = Show.find(settings.show_list, show)

        if show_object:
            settings.backlogSearchScheduler.action.searchBacklog([show_object])

        return self.redirect("/manage/backlogOverview/")

    def backlogOverview(self):
        """
        Render the backlog overview page.
        """

        t = PageTemplate(rh=self, filename="manage_backlogOverview.html")
        overview = collect_backlog_overview(settings.show_list, db.DBConnection())
        return t.render(
            show_counts=overview["show_counts"],
            show_categories=overview["show_categories"],
            total_qual=overview["total_qual"],
            show_qual_snatched=show_qual_snatched,
            total_wanted=overview["total_wanted"],
            total_qual_snatched=overview["total_qual_snatched"],
            backlog_shows=overview["backlog_shows"],
            show_sql_results=overview["show_sql_results"],
            controller="manage",
            action="backlogOverview",
            title=_("Backlog Overview"),
            header=_("Backlog Overview"),
            topmenu="manage",
        )

    @staticmethod
    def __gooey_path(name, method):
        """
        Wrapper around os.path and ntpath methods to handle both Windows and Unix paths.
        The active OS path module is tried first, followed by Windows and POSIX
        path handling. This helps handle paths created on different platforms.
        """
        result = getattr(os.path, method)(name)
        if result == name or not result:
            result = getattr(ntpath, method)(name)
            if result == name or not result:
                result = getattr(posixpath, method)(name)

        return result

    def massEdit(self):
        """
        Render the mass edit page for shows.
        Determines shared field values across selected shows so the form can
        display common settings or leave mixed settings unset.
        """
        t = PageTemplate(rh=self, filename="manage_massEdit.html")

        edit = self.get_body_arguments("edit")

        show_list = []
        show_names = []
        for show_id in edit:
            show_object = Show.find(settings.show_list, show_id)
            if show_object:
                show_list.append(show_object)
                show_names.append(show_object.name)

        season_folders_all_same = True
        last_season_folders = None

        paused_all_same = True
        last_paused = None

        default_ep_status_all_same = True
        last_default_ep_status = None

        anime_all_same = True
        last_anime = None

        sports_all_same = True
        last_sports = None

        quality_all_same = True
        last_quality = None

        subtitles_all_same = True
        last_subtitles = None

        scene_all_same = True
        last_scene = None

        air_by_date_all_same = True
        last_air_by_date = None

        root_dir_list = []

        for current_show in show_list:
            show_root_dir = self.__gooey_path(current_show.get_location, "dirname")
            if show_root_dir and show_root_dir != current_show.get_location and show_root_dir not in root_dir_list:
                root_dir_list.append(show_root_dir)

            # if we know they're not all the same then no point even bothering
            if paused_all_same:
                # if we had a value already and this value is different, then they're not all the same
                if last_paused not in (None, current_show.paused):
                    paused_all_same = False
                else:
                    last_paused = current_show.paused

            if default_ep_status_all_same:
                if last_default_ep_status not in (None, current_show.default_ep_status):
                    default_ep_status_all_same = False
                else:
                    last_default_ep_status = current_show.default_ep_status

            if anime_all_same:
                # if we had a value already and this value is different, then they're not all the same
                if last_anime not in (None, current_show.is_anime):
                    anime_all_same = False
                else:
                    last_anime = current_show.anime

            if season_folders_all_same:
                if last_season_folders not in (None, current_show.season_folders):
                    season_folders_all_same = False
                else:
                    last_season_folders = current_show.season_folders

            if quality_all_same:
                if last_quality not in (None, current_show.quality):
                    quality_all_same = False
                else:
                    last_quality = current_show.quality

            if subtitles_all_same:
                if last_subtitles not in (None, current_show.subtitles):
                    subtitles_all_same = False
                else:
                    last_subtitles = current_show.subtitles

            if scene_all_same:
                if last_scene not in (None, current_show.scene):
                    scene_all_same = False
                else:
                    last_scene = current_show.scene

            if sports_all_same:
                if last_sports not in (None, current_show.sports):
                    sports_all_same = False
                else:
                    last_sports = current_show.sports

            if air_by_date_all_same:
                if last_air_by_date not in (None, current_show.air_by_date):
                    air_by_date_all_same = False
                else:
                    last_air_by_date = current_show.air_by_date

        default_ep_status_value = last_default_ep_status if default_ep_status_all_same else None
        paused_value = last_paused if paused_all_same else None
        anime_value = last_anime if anime_all_same else None
        season_folders_value = last_season_folders if season_folders_all_same else None
        quality_value = last_quality if quality_all_same else None
        subtitles_value = last_subtitles if subtitles_all_same else None
        scene_value = last_scene if scene_all_same else None
        sports_value = last_sports if sports_all_same else None
        air_by_date_value = last_air_by_date if air_by_date_all_same else None
        ignore_words_value = None
        prefer_words_value = None
        require_words_value = None

        return t.render(
            edit_list=edit,
            show_names=show_names,
            default_ep_status_value=default_ep_status_value,
            paused_value=paused_value,
            anime_value=anime_value,
            season_folders_value=season_folders_value,
            quality_value=quality_value,
            subtitles_value=subtitles_value,
            scene_value=scene_value,
            sports_value=sports_value,
            air_by_date_value=air_by_date_value,
            root_dir_list=root_dir_list,
            title=_("Mass Edit"),
            header=_("Mass Edit"),
            controller="manage",
            action="massEdit",
            topmenu="manage",
            ignore_words_value=ignore_words_value,
            prefer_words_value=prefer_words_value,
            require_words_value=require_words_value,
        )

    def massEditSubmit(self):
        """
        Process mass edit form submission for shows.
        Handles updating show settings based on form inputs and selected shows.
        """
        paused = self.get_body_argument("paused", None)
        default_ep_status = self.get_body_argument("default_ep_status", None)
        anime = self.get_body_argument("anime", None)
        sports = self.get_body_argument("sports", None)
        scene = self.get_body_argument("scene", None)
        season_folders = self.get_body_argument("season_folders", None)
        quality_preset = self.get_body_argument("quality_preset", None)
        subtitles = self.get_body_argument("subtitles", None)
        air_by_date = self.get_body_argument("air_by_date", None)
        any_qualities = self.get_body_arguments("anyQualities")
        best_qualities = self.get_body_arguments("bestQualities")
        edit = self.get_body_arguments("edit")
        mass_ignore_words = self.get_body_argument("mass_ignore_words", None)
        mass_prefer_words = self.get_body_argument("mass_prefer_words", None)
        mass_require_words = self.get_body_argument("mass_require_words", None)
        ignore_words = self.get_body_argument("ignore_words", None)
        prefer_words = self.get_body_argument("prefer_words", None)
        require_words = self.get_body_argument("require_words", None)

        root_dir_map = {}
        for root_dir in [x for x in self.request.body_arguments if x.startswith("orig_root_dir_")]:
            old_root = self.get_body_argument(root_dir, None)
            new_root = self.get_body_argument(root_dir.replace("orig_root_dir_", "new_root_dir_"), None)
            if old_root is not None and new_root is not None:
                root_dir_map[old_root] = new_root

        errors = []
        for current_show in edit:
            current_show_errors = []
            show_object = Show.find(settings.show_list, current_show)
            if not show_object:
                continue

            show_root_dir = self.__gooey_path(show_object.get_location, "dirname")
            cur_show_dir = self.__gooey_path(show_object.get_location, "basename")
            if show_root_dir and root_dir_map.get(show_root_dir) and show_root_dir != root_dir_map.get(show_root_dir):
                new_show_dir = os.path.join(root_dir_map[show_root_dir], cur_show_dir)
                logger.info(f"For show {show_object.name} changing dir from {show_object.get_location} to {new_show_dir}")
            else:
                new_show_dir = show_object.get_location

            # Explicitly handle "enable", "disable", and "keep" states
            new_paused = 1 if paused == "enable" else (0 if paused == "disable" else show_object.paused)
            new_anime = 1 if anime == "enable" else (0 if anime == "disable" else show_object.anime)
            new_sports = 1 if sports == "enable" else (0 if sports == "disable" else show_object.sports)
            new_scene = 1 if scene == "enable" else (0 if scene == "disable" else show_object.scene)
            new_air_by_date = 1 if air_by_date == "enable" else (0 if air_by_date == "disable" else show_object.air_by_date)
            new_season_folders = 1 if season_folders == "enable" else (0 if season_folders == "disable" else show_object.season_folders)
            new_subtitles = 1 if subtitles == "enable" else (0 if subtitles == "disable" else show_object.subtitles)
            new_default_ep_status = show_object.default_ep_status if default_ep_status == "keep" else default_ep_status

            # new mass words update section
            if ignore_words == "new":
                new_ignore_words = mass_ignore_words
            elif ignore_words == "clear":
                new_ignore_words = ""
            else:
                new_ignore_words = show_object.rls_ignore_words

            if require_words == "new":
                new_require_words = mass_require_words
            elif require_words == "clear":
                new_require_words = ""
            else:
                new_require_words = show_object.rls_require_words

            if prefer_words == "new":
                new_prefer_words = mass_prefer_words
            elif prefer_words == "clear":
                new_prefer_words = ""
            else:
                new_prefer_words = show_object.rls_prefer_words

            if quality_preset == "keep":
                any_qualities, best_qualities = Quality.splitQuality(show_object.quality)
            elif try_int(quality_preset, None):
                best_qualities = []

            exceptions_list = []

            self.current_show = current_show
            self.new_show_dir = new_show_dir
            self.any_qualities = any_qualities
            self.best_qualities = best_qualities
            self.exceptions_list = exceptions_list
            self.new_default_ep_status = new_default_ep_status
            self.new_season_folders = new_season_folders
            self.new_paused = new_paused
            self.new_sports = new_sports
            self.new_subtitles = new_subtitles
            self.new_ignore_words = new_ignore_words
            self.new_prefer_words = new_prefer_words
            self.new_require_words = new_require_words
            self.new_anime = new_anime
            self.new_scene = new_scene
            self.new_air_by_date = new_air_by_date

            current_show_errors += self.editShow(direct_call=True)

            if current_show_errors:
                logger.exception(f"Errors: {current_show_errors}")
                errors.append(f"<b>{show_object.name}:</b>\n<ul>" + " ".join([f"<li>{error}</li>" for error in current_show_errors]) + "</ul>")

        if errors:
            ui.notifications.error(
                _("{num_errors:d} error{plural} while saving changes:").format(num_errors=len(errors), plural="" if len(errors) == 1 else "s"), " ".join(errors)
            )

        return self.redirect("/manage/")

    def massUpdate(self):
        """
        Process mass update actions for shows.
        Handles refreshing, updating, renaming, subtitle management, deletion, removal, and metadata updates for selected shows.
        """
        update = self.get_body_arguments("update")
        refresh = self.get_body_arguments("refresh")
        rename = self.get_body_arguments("rename")
        subtitle = self.get_body_arguments("subtitle")
        delete = self.get_body_arguments("delete")
        remove = self.get_body_arguments("remove")
        metadata = self.get_body_arguments("metadata")
        edit = self.get_body_arguments("edit")

        errors = []
        refreshes = []
        updates = []
        renames = []
        subtitles = []

        for curShowID in set(update + refresh + rename + subtitle + delete + remove + metadata):
            if curShowID == "":
                continue

            show_object = Show.find(settings.show_list, curShowID)
            if not show_object:
                continue

            if curShowID in delete:
                error, show = show_object.delete(remove_files=True)
                if error:
                    errors.append(_("Unable to delete show {show_name}: {error}").format(show_name=show_object.name, error=error))
                # don't do anything else if it's being deleted
                continue

            if curShowID in remove:
                error, show = show_object.delete(remove_files=False)
                if error:
                    errors.append(_("Unable to remove show {show_name}: {error}").format(show_name=show_object.name, error=error))
                # don't do anything else if it's being removed
                continue

            if curShowID in update:
                error, show = show_object.update(force=True)
                if error:
                    errors.append(_("Unable to update show {show_name}: {error}").format(show_name=show_object.name, error=error))
                else:
                    updates.append(show_object.name)

            # don't bother refreshing shows that were updated anyway
            if curShowID in refresh and curShowID not in update:
                error, show = show_object.refresh(force=True)
                if error:
                    errors.append(_("Unable to refresh show {show_name}: {exception_format}").format(show_name=show_object.name, exception_format=error))
                else:
                    refreshes.append(show_object.name)

            if curShowID in rename:
                settings.showQueueScheduler.action.rename_show_episodes(show_object)
                renames.append(show_object.name)

            if curShowID in subtitle:
                settings.showQueueScheduler.action.download_subtitles(show_object)
                subtitles.append(show_object.name)

        if errors:
            ui.notifications.error(_("Errors encountered"), "<br >\n".join(errors))

        message_detail = ""

        if updates:
            message_detail += "<br><b>" + _("Updates") + "</b><br><ul><li>"
            message_detail += "</li><li>".join(updates)
            message_detail += "</li></ul>"

        if refreshes:
            message_detail += "<br><b>" + _("Refreshes") + "</b><br><ul><li>"
            message_detail += "</li><li>".join(refreshes)
            message_detail += "</li></ul>"

        if renames:
            message_detail += "<br><b>" + _("Renames") + "</b><br><ul><li>"
            message_detail += "</li><li>".join(renames)
            message_detail += "</li></ul>"

        if subtitles:
            message_detail += "<br><b>" + _("Subtitles") + "</b><br><ul><li>"
            message_detail += "</li><li>".join(subtitles)
            message_detail += "</li></ul>"

        if updates + refreshes + renames + subtitles:
            ui.notifications.message(_("The following actions were queued") + ":", message_detail)

        if edit:
            return self.massEdit()

        return self.redirect("/manage/")

    def failedDownloads(self):
        """
        Handle failed downloads management.
        Processes removal of failed downloads and dead links, then redirects to the failed downloads page.
        """
        remove = self.get_body_arguments("remove[]")
        remove_dead = self.get_body_arguments("removeDead[]")
        # Prefer query limit when present; otherwise body; finally default 100
        limit = self.get_query_argument("limit", default=None) or self.get_body_argument("limit", default="100")
        failed_db_con = db.DBConnection("failed.db")

        if remove or remove_dead:
            _clear_failed_downloads(failed_db_con, remove, remove_dead)
            return self.redirect("/manage/failedDownloads/")

        failed_results, dead_results = _failed_download_rows(failed_db_con, limit)

        t = PageTemplate(rh=self, filename="manage_failedDownloads.html")

        return t.render(
            limit=limit,
            failedResults=failed_results,
            deadUrls=dead_results,
            title=_("Failed Downloads"),
            header=_("Failed Downloads"),
            topmenu="manage",
            controller="manage",
            action="failedDownloads",
        )
