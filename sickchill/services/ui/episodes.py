"""Episode lists and status changes for one show.

Status changes follow ``Home.setStatus``: an unaired episode is left alone, Downloaded
is refused when there is no file and the episode is not already snatched or downloaded,
and Failed is refused unless the episode is snatched, downloaded, or archived.
Episodes whose status actually changes are the ones queued for backlog or a failed search.
"""

import os

from sickchill import logger, settings
from sickchill.common import (
    FAILED,
    IGNORED,
    SKIPPED,
    UNAIRED,
    WANTED,
    Quality,
    cssStatusStrings,
    statusStrings,
)
from sickchill.services.ui.shows import find_show, show_row


class StatusUpdateError(Exception):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _airdate(episode) -> str:
    airdate = getattr(episode, "airdate", None)
    if hasattr(airdate, "isoformat"):
        return airdate.isoformat()
    return str(airdate or "")


def _status_name(status: int) -> str:
    try:
        return str(statusStrings[status])
    except KeyError:
        return str(status)


def _status_css(status: int) -> str:
    try:
        return str(cssStatusStrings.get(status, "archived"))
    except KeyError:
        return "archived"


def episode_rows(show) -> list[dict]:
    rows = []
    seasons = getattr(show, "episodes", None) or {}
    for season in sorted(seasons, key=lambda value: int(value)):
        for number in sorted(seasons[season], key=lambda value: int(value)):
            episode = seasons[season][number]
            if not episode:
                continue
            status = int(getattr(episode, "status", 0) or 0)
            rows.append(
                {
                    "season": int(episode.season),
                    "episode": int(episode.episode),
                    "title": str(getattr(episode, "name", "") or ""),
                    "airdate": _airdate(episode),
                    "status": status,
                    "status_name": _status_name(status),
                    "status_css": _status_css(status),
                    "location": str(getattr(episode, "location", "") or ""),
                }
            )
    return rows


def show_detail(indexer_id: int) -> dict | None:
    show = find_show(indexer_id)
    if show is None:
        return None
    detail = show_row(show)
    detail["episodes"] = episode_rows(show)
    return detail


def _episode_key(season: int, episode: int) -> str:
    return f"{season}x{episode}"


def _cached_episode(show, season: int, number: int):
    """Episode already loaded on the show. Does not create one."""
    seasons = getattr(show, "episodes", None) or {}
    season_map = seasons.get(season)
    if season_map is None:
        season_map = seasons.get(str(season))
    if not season_map:
        return None
    episode = season_map.get(number) or season_map.get(str(number))
    return episode or None


def _episode_in_database(show, season: int, number: int) -> bool:
    """True when ``tv_episodes`` has this season and episode."""
    from sickchill import db

    rows = db.DBConnection().select(
        "SELECT 1 AS present FROM tv_episodes WHERE showid = ? AND season = ? AND episode = ?",
        [getattr(show, "indexerid", None), season, number],
    )
    return bool(rows)


def _parse_episode_key(value: str) -> tuple[int, int] | None:
    season_text, separator, episode_text = str(value).partition("x")
    if not separator or not season_text or not episode_text:
        return None
    try:
        return int(season_text), int(episode_text)
    except ValueError:
        return None


def _refusal(episode, new_status: int) -> str | None:
    if episode.status == UNAIRED:
        return "unaired"
    location = getattr(episode, "location", "") or ""
    already_snatched_or_downloaded = Quality.SNATCHED + Quality.SNATCHED_PROPER + Quality.SNATCHED_BEST + Quality.DOWNLOADED
    if new_status in Quality.DOWNLOADED and episode.status not in already_snatched_or_downloaded + [IGNORED] and not os.path.isfile(location):
        return "downloaded_without_file"
    if new_status == FAILED and episode.status not in already_snatched_or_downloaded + Quality.ARCHIVED:
        return "failed_not_snatched_or_downloaded"
    return None


def _queue_changed(show, new_status: int, segments: dict) -> None:
    scheduler = getattr(settings, "searchQueueScheduler", None)
    action = getattr(scheduler, "action", None)
    if not action or not segments:
        return
    from sickchill.search import search_queue

    if new_status == WANTED and not show.paused:
        for group in segments.values():
            action.add_item(search_queue.BacklogQueueItem(show, group))
    elif new_status == FAILED:
        for group in segments.values():
            action.add_item(search_queue.FailedQueueItem(show, group))


def _sync_trakt(show, new_status: int, pairs: list[tuple[int, int]]) -> None:
    if not (settings.USE_TRAKT and settings.TRAKT_SYNC_WATCHLIST and pairs):
        return
    from sickchill import notifiers

    data = notifiers.trakt_notifier.trakt_episode_data_generate(pairs)
    if not data.get("seasons"):
        return
    update = ""
    if new_status in (WANTED, FAILED):
        update = "add"
    elif new_status in (IGNORED, SKIPPED) or new_status in Quality.DOWNLOADED + Quality.ARCHIVED:
        update = "remove"
    if update:
        notifiers.trakt_notifier.update_watchlist(show, data_episode=data, update=update)


def set_episode_status(indexer_id: int, episode_keys: list[str], new_status: int) -> dict:
    """Apply one status to the given ``seasonxepisode`` keys. Returns the updated show detail."""
    if new_status not in statusStrings:
        raise StatusUpdateError("Invalid status", 400)
    show = find_show(indexer_id)
    if show is None:
        raise StatusUpdateError("Show not in show list", 404)
    if not episode_keys:
        raise StatusUpdateError("No episodes", 400)

    new_status = int(new_status)
    updated = []
    refused = []
    segments = {}
    sql_statements = []
    trakt_pairs = []

    for key in episode_keys:
        parsed = _parse_episode_key(key)
        if parsed is None:
            refused.append({"episode": str(key), "reason": "invalid"})
            continue
        season, number = parsed
        episode = _cached_episode(show, season, number)
        if episode is None and _episode_in_database(show, season, number):
            episode = show.get_episode(season, number)
        if episode is None:
            refused.append({"episode": _episode_key(season, number), "reason": "missing"})
            continue
        with episode.lock:
            if episode.status == new_status:
                continue
            reason = _refusal(episode, new_status)
            if reason:
                logger.warning(f"Refusing to change status of {season}x{number} ({reason})")
                refused.append({"episode": _episode_key(season, number), "reason": reason})
                continue
            if episode.status in Quality.DOWNLOADED + Quality.ARCHIVED and new_status == WANTED:
                episode.release_name = ""
            episode.status = new_status
            statement = episode.get_sql() if hasattr(episode, "get_sql") else None
            if statement:
                sql_statements.append(statement)
        updated.append(_episode_key(season, number))
        trakt_pairs.append((season, number))
        if new_status in (WANTED, FAILED):
            segments.setdefault(season, []).append(episode)

    if sql_statements:
        from sickchill import db

        db.DBConnection().mass_action(sql_statements)

    _queue_changed(show, new_status, segments)
    _sync_trakt(show, new_status, trakt_pairs)

    detail = show_detail(indexer_id)
    detail["updated"] = updated
    detail["refused"] = refused
    return detail
