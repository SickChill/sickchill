import unittest
from types import SimpleNamespace
from unittest.mock import patch

from sickchill import logger, settings
from sickchill.helper import helpers
from sickchill.providers.metadata import fanart_api
from sickchill.providers.metadata.fanart_api import (
    clear_cache,
    lookup_show_images,
    register_posted_fanart_client_key,
    update_fanart_client_key,
)
from sickchill.providers.metadata.generic import GenericMetadata
from sickchill.show.indexers.handler import ShowIndexer

_POSTER = "https://assets.fanart.tv/fanart/tv/121361/tvposter-1.jpg"
_BANNER = "https://assets.fanart.tv/fanart/tv/121361/tvbanner-1.jpg"
_PROJECT_KEY = "project-key-0123456789abcdef"
_CLIENT_KEY = "personal-client-key-value"


class _Response:
    def __init__(self, status_code=200, payload=None, text="", broken_json=False):
        self.status_code = status_code
        self._payload = {} if payload is None else payload
        self.text = text or ""
        self._broken_json = broken_json

    def json(self):
        if self._broken_json:
            raise ValueError("not json")
        return self._payload


def _show(indexer=ShowIndexer.TVDB, indexerid=121361, name="Example"):
    return SimpleNamespace(name=name, indexer=indexer, indexerid=indexerid)


def _artwork():
    return {
        "tvposter": [{"url": _POSTER, "season": "0"}, {"url": _POSTER + "?2", "season": "0"}],
        "tvbanner": [{"url": _BANNER}],
        "seasonposter": [
            {"url": "https://assets.fanart.tv/fanart/tv/121361/season-1.jpg", "season": "1"},
            {"url": "https://assets.fanart.tv/fanart/tv/121361/season-0.jpg", "season": "0"},
        ],
    }


class FanartApiTests(unittest.TestCase):
    def setUp(self):
        self._api_key = settings.FANART_API_KEY
        self._client_key = settings.FANART_CLIENT_KEY
        self._censor = logger.censored_items.get(("General", "fanart_client_key"))
        self._posted_censor = logger.censored_items.get(("General", "fanart_client_key_posted"))
        self._encryption_version = settings.ENCRYPTION_VERSION
        self._encryption_secret = settings.ENCRYPTION_SECRET
        settings.FANART_API_KEY = _PROJECT_KEY
        settings.FANART_CLIENT_KEY = ""
        clear_cache()

    def tearDown(self):
        settings.FANART_API_KEY = self._api_key
        settings.FANART_CLIENT_KEY = self._client_key
        settings.ENCRYPTION_VERSION = self._encryption_version
        settings.ENCRYPTION_SECRET = self._encryption_secret
        if self._censor is None:
            logger.censored_items.pop(("General", "fanart_client_key"), None)
        else:
            logger.censored_items[("General", "fanart_client_key")] = self._censor
        if self._posted_censor is None:
            logger.censored_items.pop(("General", "fanart_client_key_posted"), None)
        else:
            logger.censored_items[("General", "fanart_client_key_posted")] = self._posted_censor
        clear_cache()

    def test_poster_banner_thumb_and_multiple(self):
        response = _Response(payload=_artwork())
        with patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=response) as get:
            self.assertEqual(lookup_show_images(_show(), "poster"), _POSTER)
            self.assertEqual(lookup_show_images(_show(), "banner"), _BANNER)
            self.assertEqual(lookup_show_images(_show(), "poster", thumb=True), _POSTER.replace("/fanart/", "/preview/"))
            self.assertEqual(lookup_show_images(_show(), "poster", multiple=True), [_POSTER, _POSTER + "?2"])
            self.assertEqual(get.call_count, 1)

        url, kwargs = get.call_args.args[0], get.call_args.kwargs
        self.assertEqual(url, "https://webservice.fanart.tv/v3.2/tv/121361")
        self.assertEqual(kwargs["timeout"], 30)
        self.assertEqual(kwargs["headers"]["api-key"], _PROJECT_KEY)
        self.assertNotIn("client-key", kwargs["headers"])
        self.assertNotIn("params", kwargs)

    def test_empty_payload_and_missing_type_are_not_lookup_failures(self):
        with patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=_Response(payload={})) as get:
            with patch("sickchill.providers.metadata.fanart_api.logger.debug") as debug:
                self.assertEqual(lookup_show_images(_show(), "poster"), "")
                self.assertEqual(lookup_show_images(_show(), "poster", multiple=True), [])
            self.assertEqual(get.call_count, 1)
            self.assertFalse(any("lookup failed" in str(call) for call in debug.call_args_list))

        clear_cache()
        payload = {"tvbanner": [{"url": _BANNER}]}
        with patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=_Response(payload=payload)):
            with patch("sickchill.providers.metadata.fanart_api.logger.debug") as debug:
                self.assertEqual(lookup_show_images(_show(), "poster"), "")
            self.assertFalse(any("lookup failed" in str(call) for call in debug.call_args_list))

    def test_season_filter(self):
        response = _Response(payload=_artwork())
        with patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=response):
            season_one = "https://assets.fanart.tv/fanart/tv/121361/season-1.jpg"
            season_zero = "https://assets.fanart.tv/fanart/tv/121361/season-0.jpg"
            self.assertEqual(lookup_show_images(_show(), "season_poster", season=1), season_one)
            self.assertEqual(lookup_show_images(_show(), "season_poster", season=0), season_zero)
            self.assertEqual(lookup_show_images(_show(), "season_poster", season=3), "")
            self.assertEqual(lookup_show_images(_show(), "season_poster", season=3, multiple=True), [])

    def test_non_tvdb_show_does_not_call_fanart(self):
        with patch("sickchill.providers.metadata.fanart_api.requests.get") as get:
            self.assertEqual(lookup_show_images(_show(indexer=ShowIndexer.TVRAGE), "poster"), "")
            self.assertEqual(lookup_show_images(_show(indexerid=0), "poster"), "")
            self.assertEqual(lookup_show_images(_show(), "not-a-type"), "")
            get.assert_not_called()

    def test_personal_key_is_sent_in_addition_to_the_project_key(self):
        settings.FANART_CLIENT_KEY = _CLIENT_KEY
        with patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=_Response(payload=_artwork())) as get:
            self.assertEqual(lookup_show_images(_show(), "poster"), _POSTER)
        headers = get.call_args.kwargs["headers"]
        self.assertEqual(headers["api-key"], _PROJECT_KEY)
        self.assertEqual(headers["client-key"], _CLIENT_KEY)

    def test_cache_is_separate_per_personal_key_and_expires(self):
        clock = {"now": 1000.0}
        with (
            patch("sickchill.providers.metadata.fanart_api.time.monotonic", lambda: clock["now"]),
            patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=_Response(payload=_artwork())) as get,
        ):
            lookup_show_images(_show(), "poster")
            settings.FANART_CLIENT_KEY = _CLIENT_KEY
            lookup_show_images(_show(), "poster")
            clock["now"] = 1000.0 + 601
            lookup_show_images(_show(), "poster")
        self.assertEqual(get.call_count, 3)
        self.assertNotIn("client-key", get.call_args_list[0].kwargs["headers"])
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["client-key"], _CLIENT_KEY)
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["api-key"], _PROJECT_KEY)

    def test_one_client_key_snapshot_is_used_for_the_request_and_the_cache(self):
        settings.FANART_CLIENT_KEY = _CLIENT_KEY
        changed = "changed-client-key-value"

        def flip_key(*_args, **_kwargs):
            settings.FANART_CLIENT_KEY = changed
            return _Response(payload=_artwork())

        with patch("sickchill.providers.metadata.fanart_api.requests.get", side_effect=flip_key) as get:
            self.assertEqual(lookup_show_images(_show(), "poster"), _POSTER)
            self.assertEqual(lookup_show_images(_show(), "poster"), _POSTER)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args_list[0].kwargs["headers"]["client-key"], _CLIENT_KEY)
        self.assertEqual(get.call_args_list[1].kwargs["headers"]["client-key"], changed)
        self.assertIn((121361, _CLIENT_KEY), fanart_api._cache)
        self.assertIn((121361, changed), fanart_api._cache)

    def test_successful_store_drops_entries_that_reached_the_ttl(self):
        clock = {"now": 1000.0}
        with (
            patch("sickchill.providers.metadata.fanart_api.time.monotonic", lambda: clock["now"]),
            patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=_Response(payload=_artwork())),
        ):
            lookup_show_images(_show(indexerid=121361), "poster")
            clock["now"] = 1000.0 + 599
            lookup_show_images(_show(indexerid=465102), "poster")
            self.assertIn((121361, ""), fanart_api._cache)
            clock["now"] = 1000.0 + 600
            lookup_show_images(_show(indexerid=463308), "poster")
        self.assertNotIn((121361, ""), fanart_api._cache)
        self.assertIn((465102, ""), fanart_api._cache)
        self.assertIn((463308, ""), fanart_api._cache)

    def test_http_error_returns_empty_and_does_not_log_keys(self):
        settings.FANART_CLIENT_KEY = _CLIENT_KEY
        response = _Response(status_code=401, text='{"error":"missing api_key or client_key parameter"}')
        with (
            patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=response) as get,
            patch("sickchill.providers.metadata.fanart_api.logger.debug") as debug,
        ):
            self.assertEqual(lookup_show_images(_show(), "poster"), "")
            self.assertEqual(lookup_show_images(_show(), "poster"), "")
        self.assertEqual(get.call_count, 2)
        logged = " ".join(str(call) for call in debug.call_args_list)
        self.assertIn("HTTP 401", logged)
        self.assertNotIn(_PROJECT_KEY, logged)
        self.assertNotIn(_CLIENT_KEY, logged)
        self.assertNotIn("webservice.fanart.tv", logged)

    def test_log_limit_does_not_keep_a_split_key(self):
        # 32 characters: longer than the 31 left after 168 characters and a space, and within 64.
        key = "abcdef0123456789abcdef0123456789"
        settings.FANART_API_KEY = key
        response = _Response(status_code=500, text=("p" * 168) + " " + key)
        with (
            patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=response),
            patch("sickchill.providers.metadata.fanart_api.logger.debug") as debug,
        ):
            self.assertEqual(lookup_show_images(_show(), "poster"), "")
        logged = " ".join(str(call) for call in debug.call_args_list)
        leaked = key[:31] in logged
        self.assertIn("HTTP 500", logged)
        self.assertFalse(leaked, "truncated fanart error text still contained the start of the key")

    def test_wrapper_logs_missing_artwork_without_lookup_failed(self):
        with (
            patch("sickchill.providers.metadata.fanart_api.requests.get", return_value=_Response(payload={})),
            patch("sickchill.providers.metadata.generic.logger.info") as info,
            patch("sickchill.providers.metadata.fanart_api.logger.debug") as debug,
        ):
            result = GenericMetadata._retrieve_show_image_urls_from_fanart(_show(), "poster")
        self.assertEqual(result, "")
        self.assertTrue(any("Could not find any poster images on Fanart.tv" in str(call) for call in info.call_args_list))
        self.assertFalse(any("lookup failed" in str(call) for call in debug.call_args_list))

    def test_posted_key_is_censored_without_dropping_the_current_key(self):
        settings.FANART_CLIENT_KEY = _CLIENT_KEY
        logger.register_censored(("General", "fanart_client_key"), _CLIENT_KEY)
        register_posted_fanart_client_key("hidden_value")
        register_posted_fanart_client_key("  ")
        self.assertEqual(logger.censored_items[("General", "fanart_client_key")], _CLIENT_KEY)
        self.assertNotIn(("General", "fanart_client_key_posted"), logger.censored_items)
        register_posted_fanart_client_key("brand-new-client-key-value")
        self.assertEqual(logger.censored_items[("General", "fanart_client_key")], _CLIENT_KEY)
        self.assertEqual(logger.censored_items[("General", "fanart_client_key_posted")], "brand-new-client-key-value")

    def test_posted_hidden_value_keeps_key_and_empty_clears_it(self):
        update_fanart_client_key(_CLIENT_KEY)
        self.assertEqual(settings.FANART_CLIENT_KEY, _CLIENT_KEY)
        update_fanart_client_key("hidden_value")
        self.assertEqual(settings.FANART_CLIENT_KEY, _CLIENT_KEY)
        update_fanart_client_key("  ")
        self.assertEqual(settings.FANART_CLIENT_KEY, "")

    def test_saved_client_key_uses_the_config_encryption_envelope(self):
        settings.ENCRYPTION_VERSION = 2
        settings.ENCRYPTION_SECRET = "unit-test-encryption-secret-key!!"
        update_fanart_client_key(_CLIENT_KEY)
        marked = helpers.encrypt_config_value(settings.FANART_CLIENT_KEY or "")
        self.assertTrue(marked.startswith("SCENC2:"))
        self.assertNotIn(_CLIENT_KEY, marked)
        self.assertEqual(helpers.decrypt_config_value(marked), _CLIENT_KEY)
        self.assertEqual(helpers.encrypt_config_value(marked), marked)
