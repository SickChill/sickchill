"""Documented fanart.tv v3.2 lookups for one TV show at a time."""

import re
import threading
import time

import requests

from sickchill import logger, settings
from sickchill.helper.common import try_int

FANART_TV_URL = "https://webservice.fanart.tv/v3.2/tv/{tvdb_id}"
_CACHE_TTL_SECONDS = 600
_cache: dict[tuple[int, str], tuple[float, dict]] = {}
_cache_lock = threading.Lock()

_TYPE_KEYS = {
    "poster": "tvposter",
    "poster_thumb": "tvposter",
    "banner": "tvbanner",
    "banner_thumb": "tvbanner",
    "fanart": "showbackground",
    "season_poster": "seasonposter",
    "season_banner": "seasonbanner",
}


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _client_key() -> str:
    return (getattr(settings, "FANART_CLIENT_KEY", None) or "").strip()


def _headers(client_key: str) -> dict[str, str]:
    headers = {"api-key": settings.FANART_API_KEY}
    if client_key:
        headers["client-key"] = client_key
    return headers


def _safe_text(text: str, client_key: str) -> str:
    # Mask before the 200-character cut. A key is at most 64 characters, so a cut
    # after 168 characters and a space can leave 31 characters of it.
    cleaned = text or ""
    for secret in (settings.FANART_API_KEY or "", client_key):
        if secret and len(secret) >= 3:
            cleaned = cleaned.replace(secret, "**********")
    return " ".join(cleaned.split())[:200]


def _cache_id(tvdb_id: int, client_key: str) -> tuple[int, str]:
    return tvdb_id, client_key


def _drop_expired(now: float) -> None:
    with _cache_lock:
        expired = [key for key, (stored_at, _payload) in _cache.items() if now - stored_at >= _CACHE_TTL_SECONDS]
        for key in expired:
            del _cache[key]


def _tvdb_id(show) -> int | None:
    from sickchill.show.indexers.handler import ShowIndexer

    if getattr(show, "indexer", None) != ShowIndexer.TVDB:
        return None
    tvdb_id = try_int(getattr(show, "indexerid", None), default_value=0)
    if tvdb_id <= 0:
        return None
    return tvdb_id


def _fetch(tvdb_id: int, show_name: str) -> dict | None:
    client_key = _client_key()
    cache_id = _cache_id(tvdb_id, client_key)
    now = time.monotonic()
    with _cache_lock:
        cached = _cache.get(cache_id)
        if cached and now - cached[0] < _CACHE_TTL_SECONDS:
            return cached[1]

    url = FANART_TV_URL.format(tvdb_id=tvdb_id)
    try:
        response = requests.get(url, headers=_headers(client_key), timeout=30)
    except requests.RequestException as error:
        logger.debug(f"Fanart.tv image lookup failed for {show_name}: {error.__class__.__name__}")
        return None

    if response.status_code != 200:
        logger.debug(f"Fanart.tv image lookup failed for {show_name}: HTTP {response.status_code} {_safe_text(response.text, client_key)}")
        return None

    try:
        payload = response.json()
    except ValueError:
        logger.debug(f"Fanart.tv image lookup failed for {show_name}: response was not JSON")
        return None

    if not isinstance(payload, dict):
        logger.debug(f"Fanart.tv image lookup failed for {show_name}: response was not a JSON object")
        return None

    with _cache_lock:
        _cache[cache_id] = (now, payload)
    _drop_expired(now)
    return payload


def lookup_show_images(show, img_type, thumb=False, season=None, multiple=False):
    """Return fanart.tv image URLs for one artwork type. Empty string, or [] when multiple."""
    empty = [] if multiple else ""
    json_key = _TYPE_KEYS.get(img_type)
    if not json_key:
        return empty

    tvdb_id = _tvdb_id(show)
    if tvdb_id is None:
        return empty

    show_name = getattr(show, "name", None) or str(tvdb_id)
    payload = _fetch(tvdb_id, show_name)
    if not payload:
        return empty

    results = payload.get(json_key) or []
    if not isinstance(results, list):
        return empty

    if season is not None:
        results = [item for item in results if isinstance(item, dict) and try_int(item.get("season"), default_value=None) == season]

    urls = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if not url:
            continue
        if thumb:
            url = re.sub("/fanart/", "/preview/", url)
        urls.append(url)

    if not urls:
        return empty
    if multiple:
        return urls
    return urls[0]


def register_posted_fanart_client_key(posted) -> None:
    """Mask a typed personal key before the rest of the config form is parsed.

    ``hidden_value`` and blanks are ignored so the key already in use stays censored.
    """
    text = (posted or "").strip()
    if not text or text == "hidden_value":
        return
    logger.register_censored(("General", "fanart_client_key_posted"), text)


def update_fanart_client_key(posted) -> None:
    """Store the Indexer / Data personal key. ``hidden_value`` keeps the current key."""
    from sickchill.helper import filters

    current = settings.FANART_CLIENT_KEY or ""
    raw = filters.unhide(current, posted or "")
    new_value = (raw or "").strip()
    if new_value != current:
        clear_cache()
    settings.FANART_CLIENT_KEY = new_value
    logger.register_censored(("General", "fanart_client_key"), settings.FANART_CLIENT_KEY)
