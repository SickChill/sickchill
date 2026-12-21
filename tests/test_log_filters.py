import logging
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from sickchill import logger, settings
from sickchill.db import _log_sql
from sickchill.views.index import webserver_thread_name


def _filtered(lines, log_filter):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sickchill.log"
        path.write_text("".join(lines), encoding="utf-8")
        previous = logger.Wrapper.instance.log_file
        logger.Wrapper.instance.log_file = str(path)
        try:
            return logger.log_data(logger.INFO, log_filter, "", 50)
        finally:
            logger.Wrapper.instance.log_file = previous


class NotificationLogFilterTests(unittest.TestCase):
    def test_notifications_includes_every_suffix(self):
        lines = [
            "2026-11-20 13:25:27 INFO :: NOTIFICATIONS :: scheduler\n",
            "2026-11-20 13:25:27 INFO :: NOTIFICATIONS-DISCORD :: sent\n",
            "2026-11-20 13:25:27 INFO :: NOTIFICATIONS-EMAIL :: sent\n",
            "2026-11-20 13:25:27 INFO :: SHOWQUEUE-UPDATE :: other\n",
        ]
        data = _filtered(lines, "NOTIFICATIONS")

        self.assertEqual(len(data), 3)
        self.assertTrue(all("NOTIFICATIONS" in line for line in data))
        self.assertFalse(any("SHOWQUEUE" in line for line in data))


class LogFilterListTests(unittest.TestCase):
    LINES = (
        "2026-11-20 13:25:27 INFO :: WEBSERVER :: listening\n",
        "2026-11-20 13:25:27 INFO :: WEBSERVER-HOME :: displayShow\n",
        "2026-11-20 13:25:27 INFO :: WEBSERVER-HOMENEWS :: news\n",
        "2026-11-20 13:25:27 INFO :: WEBSERVER-MANAGESEARCHES :: searches\n",
        "2026-11-20 13:25:27 INFO :: SEARCHQUEUE-PROPER-SEARCH :: proper\n",
        "2026-11-20 13:25:27 INFO :: FINDPROPERS :: scheduler\n",
        "2026-11-20 13:25:27 INFO :: SEARCHQUEUE-SUBTITLE-12-1x2 :: subtitle\n",
        "2026-11-20 13:25:27 INFO :: FINDSUBTITLES :: scheduler\n",
    )

    def test_removed_filters_are_gone(self):
        for name in ("SEARCHQUEUE-RSS", "ERROR", "TORNADO", "Thread"):
            self.assertNotIn(name, logger.LOG_FILTERS)

    def test_webserver_includes_every_page(self):
        data = _filtered(self.LINES, "WEBSERVER")

        self.assertEqual(len(data), 4)
        self.assertTrue(all("WEBSERVER" in line for line in data))

    def test_webserver_home_includes_home_pages_only(self):
        data = _filtered(self.LINES, "WEBSERVER-HOME")

        self.assertEqual(len(data), 2)
        self.assertTrue(any("WEBSERVER-HOME ::" in line for line in data))
        self.assertTrue(any("WEBSERVER-HOMENEWS ::" in line for line in data))

    def test_proper_search_is_separate_from_the_scheduler(self):
        data = _filtered(self.LINES, "SEARCHQUEUE-PROPER-SEARCH")

        self.assertEqual(len(data), 1)
        self.assertIn("SEARCHQUEUE-PROPER-SEARCH", data[0])

    def test_subtitle_search_includes_episode_jobs(self):
        data = _filtered(self.LINES, "SEARCHQUEUE-SUBTITLE")

        self.assertEqual(len(data), 1)
        self.assertIn("SEARCHQUEUE-SUBTITLE-12-1x2", data[0])


class WebServerThreadNameTests(unittest.TestCase):
    def test_page_name_has_no_pool_index(self):
        class Home:
            pass

        self.assertEqual(webserver_thread_name(Home()), "WEBSERVER-HOME")

    def test_async_call_renames_the_worker(self):
        class Home:
            pass

        handler = Home()
        worker = threading.current_thread()
        previous = worker.name
        try:
            from sickchill.views.index import WebHandler

            WebHandler.async_call(handler, lambda: worker.name, 0)
            self.assertEqual(worker.name, "WEBSERVER-HOME")
        finally:
            worker.name = previous


def _format_censored(msg: str) -> str:
    record = logging.LogRecord("sickchill", logging.DEBUG, __file__, 1, msg, (), None)
    return logger.DispatchFormatter("{message}").format(record)


class LogCensorTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(logger.censored_items)
        logger.censored_items.clear()

    def tearDown(self):
        logger.censored_items.clear()
        logger.censored_items.update(self._saved)

    def test_register_skips_none_and_placeholders(self):
        logger.register_censored(("t", "none"), None)
        logger.register_censored(("t", "none_str"), "None")
        logger.register_censored(("t", "zero"), "0")
        logger.register_censored(("t", "short"), "ab")
        logger.register_censored(("t", "empty"), "")
        self.assertEqual(logger.censored_items, {})

    def test_none_placeholder_is_not_hashed_in_quality_or_client_logs(self):
        logger.register_censored(("t", "none"), "None")
        quality_line = "Any,Best = [ 720p HDTV, 1080p HDTV ] [ None ] Found = [ 1080p WEB-DL ]"
        formatted = _format_censored(quality_line)
        self.assertIn("None", formatted)
        self.assertNotIn(logger.CENSOR_PLACEHOLDER, formatted)

        client_line = "Posting as file with {'ratio_limit': None, 'seeding_time_limit': None, 'tags': 'sickchill'}"
        formatted = _format_censored(client_line)
        self.assertIn("None", formatted)
        self.assertNotIn(logger.CENSOR_PLACEHOLDER, formatted)

        pp_line = "Processing /tmp/show.mkv (None)"
        formatted = _format_censored(pp_line)
        self.assertIn("(None)", formatted)

    def test_password_and_username_are_hashed(self):
        logger.register_censored(("PROVIDERS", "torrentday.username"), "stephenbkk28")
        logger.register_censored(("PROVIDERS", "torrentday.password"), "TowerDestroyer28")
        formatted = _format_censored("With post data: username=stephenbkk28&password=TowerDestroyer28&submit.x=0&submit.y=0")
        self.assertNotIn("stephenbkk28", formatted)
        self.assertNotIn("TowerDestroyer28", formatted)
        self.assertIn("username=" + logger.CENSOR_PLACEHOLDER, formatted)
        self.assertIn("password=" + logger.CENSOR_PLACEHOLDER, formatted)
        self.assertIn("submit.x=0", formatted)

    def test_redact_post_body_masks_form_and_json(self):
        form = logger.redact_post_body("username=stephenbkk28&password=TowerDestroyer28&submit.x=0&submit.y=0")
        self.assertIn("username=" + logger.CENSOR_PLACEHOLDER, form)
        self.assertIn("password=" + logger.CENSOR_PLACEHOLDER, form)
        self.assertIn("submit.x=0", form)

        payload = logger.redact_post_body('{"method": "auth.login", "params": [], "password": "secret-pass"}')
        self.assertNotIn("secret-pass", payload)
        self.assertIn(logger.CENSOR_PLACEHOLDER, payload)
        self.assertIn("auth.login", payload)

    def test_query_censor_masks_fanart_client_key(self):
        formatted = _format_censored("https://example.test/tv/1?api_key=projsecret123456&client_key=personalsecret456")
        self.assertNotIn("projsecret123456", formatted)
        self.assertNotIn("personalsecret456", formatted)
        self.assertIn("api_key=**********", formatted)
        self.assertIn("client_key=**********", formatted)

        dashed = _format_censored("https://example.test/tv/1?client-key=personalsecret456")
        self.assertNotIn("personalsecret456", dashed)
        self.assertIn("client-key=**********", dashed)

        form = logger.redact_post_body("client_key=personalsecret456&ok=1")
        self.assertNotIn("personalsecret456", form)
        self.assertIn("ok=1", form)

    def test_register_replaces_previous_value(self):
        logger.register_censored(("t", "password"), "old-secret-value")
        logger.register_censored(("t", "password"), "new-secret-value")
        formatted = _format_censored("old-secret-value new-secret-value")
        self.assertIn("old-secret-value", formatted)
        self.assertNotIn("new-secret-value", formatted)


def _log_data(lines, min_level=logger.INFO, log_filter="<NONE>", log_search="", max_lines=50, rotated=None, since=None):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sickchill.log"
        path.write_text("".join(lines), encoding="utf-8")
        if rotated:
            (Path(tmp) / "sickchill.1.log").write_text("".join(rotated), encoding="utf-8")
        previous = logger.Wrapper.instance.log_file
        logger.Wrapper.instance.log_file = str(path)
        try:
            with mock.patch.object(settings, "DEBUG", True), mock.patch.object(settings, "DBDEBUG", True):
                return logger.log_data(min_level, log_filter, log_search, max_lines, since)
        finally:
            logger.Wrapper.instance.log_file = previous


def _format_record(level: int, msg: str) -> str:
    record = logging.LogRecord("sickchill", level, __file__, 1, msg, (), None)
    return logger.DispatchFormatter("{message}").format(record)


class MultiLineEntryTests(unittest.TestCase):
    # Pre-fix DB format: the query spans several lines and only the first has a header.
    OLD_DB_LINES = (
        "2026-12-19 10:15:01 INFO :: MAIN :: before\n",
        "2026-12-19 10:15:02 DB :: WEBSERVER-ERRORLOGS :: sickchill.db: \n",
        "            SELECT\n",
        "                COUNT(*) AS total\n",
        "            FROM tv_episodes\n",
        "         with args [1, 2]\n",
        "2026-12-19 10:15:03 INFO :: MAIN :: after\n",
    )

    TRACEBACK_LINES = (
        "2026-12-19 10:16:00 ERROR :: POSTPROCESSOR :: Failed\n",
        "Traceback (most recent call last):\n",
        '  File "x.py", line 1, in <module>\n',
        "ValueError: boom\n",
        "2026-12-19 10:16:01 INFO :: MAIN :: next\n",
    )

    def test_continuation_lines_follow_their_entry_filter(self):
        data = _log_data(self.OLD_DB_LINES, min_level=logger.DEBUG)

        self.assertEqual(data, ["2026-12-19 10:15:03 INFO :: MAIN :: after\n", "2026-12-19 10:15:01 INFO :: MAIN :: before\n"])

    def test_continuation_lines_are_kept_with_their_entry_in_file_order(self):
        data = _log_data(self.OLD_DB_LINES, min_level=logger.DB)

        self.assertEqual(
            data[1:6],
            [
                "2026-12-19 10:15:02 DB :: WEBSERVER-ERRORLOGS :: sickchill.db:\n",
                "            SELECT\n",
                "                COUNT(*) AS total\n",
                "            FROM tv_episodes\n",
                "         with args [1, 2]\n",
            ],
        )
        self.assertFalse(any(line.startswith("AA ") for line in data))

    def test_traceback_stays_with_its_error(self):
        data = _log_data(self.TRACEBACK_LINES, min_level=logger.ERROR)

        self.assertEqual(len(data), 4)
        self.assertIn("ERROR :: POSTPROCESSOR", data[0])
        self.assertEqual(data[2], '  File "x.py", line 1, in <module>\n')  # indentation kept
        self.assertEqual(data[-1], "ValueError: boom\n")

    def test_thread_filter_drops_the_whole_entry(self):
        data = _log_data(self.TRACEBACK_LINES, min_level=logger.DEBUG, log_filter="MAIN")

        self.assertEqual(data, ["2026-12-19 10:16:01 INFO :: MAIN :: next\n"])

    def test_search_matches_a_continuation_line_and_returns_the_entry(self):
        data = _log_data(self.TRACEBACK_LINES, log_search="boom")

        self.assertEqual(len(data), 4)
        self.assertIn("ERROR :: POSTPROCESSOR", data[0])

    def test_lines_without_any_header_are_still_shown(self):
        data = _log_data(("stray output\n", "2026-12-19 10:16:01 INFO :: MAIN :: next\n"))

        self.assertEqual(data, ["2026-12-19 10:16:01 INFO :: MAIN :: next\n", "AA stray output\n"])


class SoftLineTests(unittest.TestCase):
    def test_round_trip_keeps_newlines_backslashes_and_spaces(self):
        text = "SELECT 'a  b'\n    FROM t\nWHERE path = 'C:\\new\\\\share'"

        encoded = logger.soft_lines(text)

        self.assertNotIn("\n", encoded)
        self.assertEqual(logger.expand_soft_lines(encoded), text)

    def test_formatter_writes_db_entries_on_one_line(self):
        formatted = _format_record(logger.DB, "sickchill.db: SELECT\n    COUNT(*)\nFROM t")

        self.assertEqual(formatted, "sickchill.db: SELECT\\n    COUNT(*)\\nFROM t")

    def test_each_handler_escapes_a_db_entry_once(self):
        # The console and file handlers each format the same record.
        record = logging.LogRecord("sickchill", logger.DB, __file__, 1, "sickchill.db: SELECT\n    COUNT(*) FROM 'C:\\x'", (), None)
        console = logger.DispatchFormatter("{message}").format(record)
        log_file = logger.DispatchFormatter("{message}").format(record)

        self.assertEqual(console, "sickchill.db: SELECT\\n    COUNT(*) FROM 'C:\\\\x'")
        self.assertEqual(log_file, console)

    def test_formatter_leaves_other_levels_alone(self):
        formatted = _format_record(logging.INFO, "line one\nline two C:\\new")

        self.assertEqual(formatted, "line one\nline two C:\\new")

    def test_viewer_expands_db_entries_with_indentation(self):
        line = "2026-12-19 10:15:02 DB :: WEBSERVER-ERRORLOGS :: sickchill.db: SELECT\\n    COUNT(*) AS total\\nFROM tv_episodes with args [1]\n"

        data = _log_data((line,), min_level=logger.DB)

        self.assertEqual(
            data, ["2026-12-19 10:15:02 DB :: WEBSERVER-ERRORLOGS :: sickchill.db: SELECT\n    COUNT(*) AS total\nFROM tv_episodes with args [1]\n"]
        )

    def test_viewer_hides_one_line_db_entries_above_db_level(self):
        line = "2026-12-19 10:15:02 DB :: WEBSERVER-ERRORLOGS :: sickchill.db: SELECT\\n    COUNT(*)\n"

        self.assertEqual(_log_data((line,), min_level=logger.DEBUG), [])

    def test_search_matches_the_decoded_db_text(self):
        # Stored as C:\\new (escaped); the page shows, and the user searches for, C:\new.
        line = "2026-12-19 10:15:02 DB :: MAIN :: sickchill.db: SELECT path FROM t WHERE path = 'C:\\\\new'\n"

        data = _log_data((line,), log_search="C:\\new")

        self.assertEqual(data, ["2026-12-19 10:15:02 DB :: MAIN :: sickchill.db: SELECT path FROM t WHERE path = 'C:\\new'\n"])

    def test_viewer_does_not_expand_other_levels(self):
        line = "2026-12-19 10:15:02 INFO :: MAIN :: C:\\new\n"

        self.assertEqual(_log_data((line,)), [line])

    def test_query_source_indentation_is_removed_for_logging(self):
        query = """
            SELECT
                COUNT(*) AS total
            FROM tv_episodes
        """

        self.assertEqual(_log_sql(query), "SELECT\n    COUNT(*) AS total\nFROM tv_episodes")


class ViewLogLiveUpdateTests(unittest.TestCase):
    @staticmethod
    def _handler(**body):
        from sickchill.views.logs import ErrorLogs

        handler = ErrorLogs.__new__(ErrorLogs)
        handler.get_body_argument = lambda name, default=None: body.get(name, default)
        handler.set_header = mock.Mock()
        return handler

    def test_log_only_returns_the_log_text_without_rendering_the_page(self):
        handler = self._handler(log_only="1")

        with mock.patch("sickchill.logger.log_data", return_value=["b\n", "a\n"]), mock.patch("sickchill.views.logs.PageTemplate") as template:
            self.assertEqual(handler.viewlog(), "b\na\n")

        template.assert_not_called()

    def test_log_only_is_served_as_plain_text(self):
        # Log lines can hold outside text; the browser must never treat it as HTML.
        handler = self._handler(log_only="1")
        line = '2026-12-19 10:15:02 INFO :: SEARCHQUEUE :: Found <img src=x onerror="alert(1)">\n'

        with mock.patch("sickchill.logger.log_data", return_value=[line]):
            self.assertEqual(handler.viewlog(), line)

        handler.set_header.assert_called_once_with("Content-Type", "text/plain; charset=UTF-8")

    def test_full_page_is_rendered_without_log_only(self):
        handler = self._handler()

        with mock.patch("sickchill.logger.log_data", return_value=["a\n"]), mock.patch("sickchill.views.logs.PageTemplate") as template:
            handler.viewlog()

        template.assert_called_once()
        self.assertEqual(template.return_value.render.call_args.kwargs["log_lines"], ["a"])
        self.assertEqual(template.return_value.render.call_args.kwargs["max_lines"], 500)


class FilteredHistoryTests(unittest.TestCase):
    CURRENT = (
        "2026-12-19 10:16:01 INFO :: MAIN :: oldest current\n",
        "2026-12-19 10:16:02 INFO :: MAIN :: middle\n",
        "2026-12-19 10:16:03 INFO :: MAIN :: newest\n",
    )
    ROTATED = (
        "2026-12-19 10:15:01 INFO :: SEARCHQUEUE :: oldest match\n",
        "2026-12-19 10:15:02 INFO :: SEARCHQUEUE :: older match\n",
    )

    def test_filter_fills_from_rotated_logs(self):
        data = _log_data(self.CURRENT, log_filter="SEARCHQUEUE", max_lines=2, rotated=self.ROTATED)

        self.assertEqual(
            data,
            [
                "2026-12-19 10:15:02 INFO :: SEARCHQUEUE :: older match\n",
                "2026-12-19 10:15:01 INFO :: SEARCHQUEUE :: oldest match\n",
            ],
        )

    def _opened_log_files(self, lines, **kwargs):
        opened = []
        real_open = open

        def tracking_open(file, *args, **open_kwargs):
            opened.append(str(file))
            return real_open(file, *args, **open_kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sickchill.log"
            path.write_text("".join(lines), encoding="utf-8")
            rotated = kwargs.pop("rotated", None)
            if rotated:
                (Path(tmp) / "sickchill.1.log").write_text("".join(rotated), encoding="utf-8")
            previous = logger.Wrapper.instance.log_file
            logger.Wrapper.instance.log_file = str(path)
            try:
                with (
                    mock.patch.object(settings, "DEBUG", True),
                    mock.patch.object(settings, "DBDEBUG", True),
                    mock.patch("builtins.open", tracking_open),
                ):
                    data = logger.log_data(
                        kwargs.get("min_level", logger.INFO),
                        kwargs.get("log_filter", "<NONE>"),
                        kwargs.get("log_search", ""),
                        kwargs.get("max_lines", 50),
                        kwargs.get("since"),
                    )
            finally:
                logger.Wrapper.instance.log_file = previous

        return data, opened

    def test_filter_stops_reading_backups_once_the_current_file_fills_the_limit(self):
        current = tuple(f"2026-12-19 10:16:0{index} INFO :: SEARCHQUEUE :: current {index}\n" for index in range(1, 4))
        data, opened = self._opened_log_files(current, log_filter="SEARCHQUEUE", max_lines=2, rotated=self.ROTATED)

        self.assertEqual(
            data,
            [
                "2026-12-19 10:16:03 INFO :: SEARCHQUEUE :: current 3\n",
                "2026-12-19 10:16:02 INFO :: SEARCHQUEUE :: current 2\n",
            ],
        )
        self.assertTrue(any(path.endswith("sickchill.log") for path in opened))
        self.assertFalse(any(path.endswith("sickchill.1.log") for path in opened))

    def test_since_stops_reading_backups_when_the_cutoff_leaves_nothing_new(self):
        data, opened = self._opened_log_files(
            self.CURRENT,
            log_filter="SEARCHQUEUE",
            max_lines=2,
            rotated=self.ROTATED,
            since="2026-12-19 10:16:04",
        )

        self.assertEqual(data, [])
        self.assertTrue(any(path.endswith("sickchill.log") for path in opened))
        self.assertFalse(any(path.endswith("sickchill.1.log") for path in opened))

    def test_since_keeps_a_timestamped_continuation_line(self):
        lines = (
            "2026-12-19 10:16:00 ERROR :: MAIN :: Failed\n",
            "2026-12-19 10:15:00 was the previous attempt\n",
            "2026-12-19 10:16:01 INFO :: MAIN :: next\n",
        )
        data = _log_data(lines, min_level=logger.ERROR, max_lines=10, since="2026-12-19 10:16:00")

        self.assertEqual(
            data,
            [
                "2026-12-19 10:16:00 ERROR :: MAIN :: Failed\n",
                "2026-12-19 10:15:00 was the previous attempt\n",
            ],
        )

    def test_since_keeps_a_continuation_line_that_starts_with_aa(self):
        lines = (
            "2026-12-19 10:16:00 ERROR :: MAIN :: Failed\n",
            "AA still part of the error\n",
            "2026-12-19 10:16:01 INFO :: MAIN :: next\n",
        )
        data = _log_data(lines, min_level=logger.ERROR, max_lines=10, since="2026-12-19 10:16:00")

        self.assertEqual(
            data,
            [
                "2026-12-19 10:16:00 ERROR :: MAIN :: Failed\n",
                "AA still part of the error\n",
            ],
        )

    def test_since_returns_only_lines_at_or_after_the_timestamp(self):
        data = _log_data(self.CURRENT, max_lines=10, since="2026-12-19 10:16:02")

        self.assertEqual(
            data,
            [
                "2026-12-19 10:16:03 INFO :: MAIN :: newest\n",
                "2026-12-19 10:16:02 INFO :: MAIN :: middle\n",
            ],
        )

    def test_viewlog_caps_max_lines_and_passes_since(self):
        handler = ViewLogLiveUpdateTests._handler(max_lines="9000", since="2026-12-19 10:16:02", log_only="1")

        with mock.patch("sickchill.logger.log_data", return_value=[]) as log_data:
            handler.viewlog()

        log_data.assert_called_once_with(logger.INFO, "<NONE>", "", 5000, "2026-12-19 10:16:02")
