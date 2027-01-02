from datetime import timedelta
from operator import itemgetter
from typing import ClassVar

from sickchill import settings
from sickchill.common import UNAIRED, WANTED, Quality
from sickchill.db import DBConnection
from sickchill.helper.common import dateFormat, timeFormat, try_int
from sickchill.helper.network_timezones import parse_date_time, sc_today
from sickchill.helper.quality import get_quality_string
from sickchill.helper.scdatetime import scdatetime

SNATCHED = Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST  # type = list


class ComingEpisodes(object):
    """
    Snatched: snatched but not yet processed (no re-downloads)
    Missed:   yesterday...(less than settings.COMING_EPS_MISSED_RANGE)
    Today:    today
    Soon:     tomorrow till next week
    Later:    later than next week
    """

    categories: ClassVar[list] = ["snatched", "missed", "today", "soon", "later"]
    sorts: ClassVar[dict] = {
        # When air times match, order by show name then episode number.
        "date": itemgetter("snatchedsort", "localtime", "show_name", "episode"),
        "network": itemgetter("network", "localtime", "show_name", "episode"),
        "show": itemgetter("show_name", "localtime", "episode"),
    }

    def __init__(self):
        pass

    @staticmethod
    def get_coming_episodes(categories, sort, group, paused=settings.COMING_EPS_DISPLAY_PAUSED):
        """
        :param categories: The categories of coming episodes. See ``ComingEpisodes.categories``
        :param sort: The sort to apply to the coming episodes. See ``ComingEpisodes.sorts``
        :param group: ``True`` to group the coming episodes by category, ``False`` otherwise
        :param paused: ``True`` to include paused shows, ``False`` otherwise
        :return: The list of coming episodes
        """

        categories = ComingEpisodes._get_categories(categories)
        sort = ComingEpisodes._get_sort(sort)

        today = sc_today().toordinal()
        recently = (sc_today() - timedelta(days=settings.COMING_EPS_MISSED_RANGE)).toordinal()
        next_week = (sc_today() + timedelta(days=7)).toordinal()

        db = DBConnection(row_type="dict")
        fields_to_select = ", ".join(
            [
                "airdate",
                "airs",
                "e.description as description",
                "episode",
                "imdb_id",
                "e.indexer",
                "indexer_id",
                "e.location",
                "name",
                "network",
                "paused",
                "quality",
                "runtime",
                "season",
                "show_name",
                "showid",
                "e.status as epstatus",
                "s.status",
                "custom_name",
            ]
        )

        status_list = [WANTED, UNAIRED] + SNATCHED

        next_airdates = {}
        for row in db.select(
            # Rows without a season or episode number are invalid, and the main query below skips them.
            # Skip them here too, or such a row can shrink a show's window and hide its real next episode.
            "SELECT showid, MIN(airdate) AS airdate FROM tv_episodes WHERE airdate >= ? AND status IN (?, ?) "
            "AND season IS NOT NULL AND episode IS NOT NULL GROUP BY showid",
            [today, UNAIRED, WANTED],
        ):
            next_airdates[row["showid"]] = row["airdate"]

        show_uppers = {}
        global_upper = next_week
        for show_obj in settings.show_list:
            next_air_date = next_airdates.get(show_obj.indexerid, "")
            show_obj.next_airdate = next_air_date
            # Upper bound must cover at least the "soon" window (through next_week).
            upper = max(try_int(next_air_date) or today, next_week)
            show_uppers[show_obj.indexerid] = upper
            global_upper = max(global_upper, upper)

        results = []
        if settings.show_list:
            results = db.select(
                "SELECT DISTINCT {0} ".format(fields_to_select) + "FROM tv_episodes e "
                "JOIN tv_shows s ON s.indexer_id = e.showid "
                "WHERE airdate <= ? "
                "AND airdate >= ? "
                # Rows without a season or episode number are invalid; the startup sanity check reports them.
                "AND e.season IS NOT NULL AND e.episode IS NOT NULL "
                "AND e.status IN (" + ",".join(["?"] * len(status_list)) + ")",
                [global_upper, recently] + status_list,
            )
            results = [item for item in results if item["showid"] in show_uppers and try_int(item["airdate"]) <= show_uppers[item["showid"]]]

        for index, item in enumerate(results):
            results[index]["localtime"] = scdatetime.convert_to_setting(parse_date_time(item["airdate"], item["airs"], item["network"]))
            results[index]["snatchedsort"] = int(item["epstatus"] not in SNATCHED)
            if item["custom_name"]:
                results[index]["show_name"] = item["custom_name"]

        results.sort(key=ComingEpisodes.sorts[sort])

        if not group:
            return results

        grouped_results = ComingEpisodes._get_categories_map(categories)

        for result in results:
            if result["paused"] and not paused:
                continue

            result["airs"] = str(result["airs"]).replace("am", " AM").replace("pm", " PM").replace("  ", " ")
            result["airdate"] = result["localtime"].toordinal()

            if result["epstatus"] in SNATCHED:
                if result["location"]:
                    continue

                category = "snatched"
            elif result["airdate"] < today:
                category = "missed"
            elif result["airdate"] >= next_week:
                category = "later"
            elif result["airdate"] == today:
                category = "today"
            else:
                category = "soon"

            if categories and category not in categories:
                continue

            if not result["network"]:
                result["network"] = ""

            result["quality"] = get_quality_string(result["quality"])
            result["airs"] = scdatetime.scftime(result["localtime"], t_preset=timeFormat).lstrip("0").replace(" 0", " ")
            result["weekday"] = 1 + result["localtime"].weekday()
            result["tvdbid"] = result["indexer_id"]
            result["airdate"] = scdatetime.scfdate(result["localtime"], d_preset=dateFormat)
            result["localtime"] = result["localtime"].toordinal()

            grouped_results[category].append(result)

        return grouped_results

    @staticmethod
    def _get_categories(categories):
        if not categories:
            return []

        if not isinstance(categories, list):
            return categories.split("|")

        return categories

    @staticmethod
    def _get_categories_map(categories):
        if not categories:
            return {}

        return {category: [] for category in categories}

    @staticmethod
    def _get_sort(sort):
        sort = sort.lower() if sort else ""

        if sort not in list(ComingEpisodes.sorts):
            return "date"

        return sort
