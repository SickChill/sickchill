from typing import TYPE_CHECKING, Union

from sickchill import settings
from sickchill.common import SKIPPED, WANTED, Quality
from sickchill.db import DBConnection
from sickchill.helper.exceptions import MultipleShowObjectsException

if TYPE_CHECKING:
    from sickchill.tv import TVShow


def _status_in(statuses):
    values = [int(status) for status in statuses]
    return "(" + ",".join("?" * len(values)) + ")", values


class Show(object):
    @staticmethod
    def find(shows: list, indexer_id: Union[int, str]) -> Union["TVShow", None]:
        """
        Find a show by its indexer id in the provided list of shows
        :param shows: The list of shows to search in
        :param indexer_id: The indexer id of the desired show
        :return: The desired show if found, ``None`` if not found
        :throw: ``MultipleShowObjectsException`` if multiple shows match the provided ``indexer_id``
        """
        if not (indexer_id and shows):
            return None

        if isinstance(indexer_id, list):
            if not isinstance(indexer_id[0], (int, str)):
                return None

            indexer_ids = [int(x) for x in indexer_id]
        else:
            if not isinstance(indexer_id, (int, str)):
                return None
            indexer_ids = [int(indexer_id)]

        results = [show for show in shows if show.indexerid in indexer_ids]

        if not results:
            return None

        if len(results) == 1:
            return results[0]

        raise MultipleShowObjectsException()

    @staticmethod
    def find_name(shows: list, name: str) -> Union["TVShow", None]:
        """
        Find a show by its namer in the provided list of shows
        :param shows: The list of shows to search in
        :param name: The known name of the desired show
        :return: The desired show if found, ``None`` if not found
        :throw: ``MultipleShowObjectsException`` if multiple shows match the provided ``indexer_id``
        """
        if not (name and shows):
            return None

        if isinstance(name, list):
            names = name
            for item in names:
                if not isinstance(item, str):
                    return None
        else:
            if not isinstance(name, str):
                return None

            names = [name]

        results = [show for show in shows if show.name in names]

        if not results:
            return None

        if len(results) == 1:
            return results[0]

        raise MultipleShowObjectsException()

    @staticmethod
    def overall_stats() -> dict:
        from sickchill.helper.network_timezones import sc_today

        db = DBConnection()
        shows = settings.show_list
        today = sc_today().toordinal()

        downloaded_status = Quality.DOWNLOADED + Quality.ARCHIVED
        snatched_status = Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST
        total_status = [SKIPPED, WANTED]

        downloaded_sql, downloaded_args = _status_in(downloaded_status)
        snatched_sql, snatched_args = _status_in(snatched_status)
        backlog_sql, backlog_args = _status_in(total_status)
        # Downloaded wins over snatched, matching the previous if/elif scan.
        # Total still excludes FAILED. Home per-show totals include it.
        sql = f"""
            SELECT
                COALESCE(SUM(CASE WHEN status IN {downloaded_sql} THEN 1 ELSE 0 END), 0) AS downloaded,
                COALESCE(SUM(CASE WHEN status NOT IN {downloaded_sql} AND status IN {snatched_sql} THEN 1 ELSE 0 END), 0) AS snatched,
                COALESCE(SUM(CASE
                    WHEN status IN {downloaded_sql} THEN 1
                    WHEN status IN {snatched_sql} THEN 1
                    WHEN airdate <= ? AND status IN {backlog_sql} THEN 1
                    ELSE 0
                END), 0) AS total
            FROM tv_episodes
            WHERE season > 0 AND episode > 0 AND airdate > 1
        """
        args = [
            *downloaded_args,
            *downloaded_args,
            *snatched_args,
            *downloaded_args,
            *snatched_args,
            today,
            *backlog_args,
        ]
        row = db.select(sql, args)
        downloaded = snatched = total = 0
        if row:
            downloaded = int(row[0]["downloaded"] or 0)
            snatched = int(row[0]["snatched"] or 0)
            total = int(row[0]["total"] or 0)

        return {
            "episodes": {
                "downloaded": downloaded,
                "snatched": snatched,
                "total": total,
            },
            "shows": {
                "active": len([show for show in shows if show.paused == 0 and show.status == "Continuing"]),
                "total": len(shows),
            },
        }

    @staticmethod
    def validate_indexer_id(show_or_id: Union["TVShow", str, int], show_list: list | None = None) -> (Union[str, None], Union["TVShow", None]):
        """
        Check that the provided indexer_id is valid and corresponds with a known show
        :param show_or_id: The indexer id or object to check
        :param show_list: The list of shows to check against
        :return: A tuple containing:
         - an error message if the indexer id is not correct, ``None`` otherwise
         - the show object corresponding to ``indexer_id`` if it exists, ``None`` otherwise
        """

        # NOTE: cannot import TVShow here because of circular import, check this way
        if hasattr(show_or_id, "custom_name"):
            return None, show_or_id

        try:
            indexer_id = int(show_or_id)
        except (TypeError, ValueError):
            return _("Invalid show ID") + f" {show_or_id}", None

        if not show_list:
            show_list = settings.show_list

        try:
            show = Show.find(show_list, indexer_id)
        except MultipleShowObjectsException:
            return "Unable to find the specified show", None

        if show is None:
            return "Unable to find the specified show", None

        return None, show

    @staticmethod
    def pause(show_or_id: Union[int, str, "TVShow"], pause: Union[bool, None] = None) -> (Union[str, None], Union["TVShow", None]):
        """
        Change the pause state of a show
        :param show_or_id: The unique id or object of the show to update
        :param pause: ``True`` to pause the show, ``False`` to resume the show, ``None`` to toggle the pause state
        :return: A tuple containing:
         - an error message if the pause state could not be changed, ``None`` otherwise
         - the show object that was updated, if it exists, ``None`` otherwise
        """

        error, show = Show.validate_indexer_id(show_or_id)
        if error is not None:
            return error, show

        return show.pause(pause=pause)

    @staticmethod
    def refresh(show_or_id: Union[int, str, "TVShow"], force: bool = False, front: bool = False) -> (Union[str, None], Union["TVShow", None]):
        """
        Refresh a show moved to tv.py
        :param show_or_id: The unique id or object of the show to refresh. force: Force refresh
        :param force: to purposely refresh the show
        :param front: Prefer USER priority for UI-triggered refreshes
        """

        error, show = Show.validate_indexer_id(show_or_id)
        if error is not None:
            return error, show

        # Delegate to the instance method
        return show.refresh(force=force, front=front)

    @staticmethod
    def update(show_or_id: Union[int, str, "TVShow"], force: bool = False, front: bool = False) -> (Union[str, None], Union["TVShow", None]):
        """
        Queue a show update from the indexer.
        :param show_or_id: The unique id or object of the show to update
        :param force: Force update
        :param front: Prefer USER priority for UI-triggered updates
        :return: A tuple containing:
         - an error message if the show could not be updated, ``None`` otherwise
         - the show object, if it exists, ``None`` otherwise
        """
        error, show = Show.validate_indexer_id(show_or_id)
        if error is not None:
            return error, show

        return show.update(force=force, front=front)

    @staticmethod
    def delete(show_or_id: Union[int, str, "TVShow"], remove_files: bool = False) -> (Union[str, None], Union["TVShow", None]):
        """
        Try to delete a show
        :param show_or_id: The unique id or object of the show to delete
        :param remove_files: ``True`` to remove the files associated with the show, ``False`` otherwise
        :return: A tuple containing:
         - an error message if the show could not be deleted, ``None`` otherwise
         - the show object that was deleted, if it exists, ``None`` otherwise
        """
        error, show = Show.validate_indexer_id(show_or_id)
        if error is not None:
            return error, show

        return show.delete(remove_files=remove_files)
