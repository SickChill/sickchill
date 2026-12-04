"""Plain show records for the shows page and ``/api/ui/shows``."""

from sickchill import settings
from sickchill.show.Show import Show


def show_row(show) -> dict:
    """One show as plain values. Does not scan episodes."""
    return {
        "name": str(getattr(show, "name", "") or ""),
        "indexer_id": int(getattr(show, "indexerid", 0) or 0),
        "start_year": int(getattr(show, "startyear", 0) or 0),
        "imdb_id": str(getattr(show, "imdb_id", "") or ""),
        "paused": bool(getattr(show, "paused", 0)),
        "status": str(getattr(show, "status", "") or ""),
        "network": str(getattr(show, "network", "") or ""),
    }


def list_shows() -> list[dict]:
    """Return the library as plain dicts. Does not scan episodes."""
    return [show_row(show) for show in list(settings.show_list or [])]


def find_show(indexer_id: int):
    return Show.find(settings.show_list, int(indexer_id))
