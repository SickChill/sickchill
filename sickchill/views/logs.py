import sickchill
from sickchill import logger
from sickchill.helper import try_int
from sickchill.logging.weblog import WebErrorViewer
from sickchill.views.common import PageTemplate
from sickchill.views.http import addslash
from sickchill.views.index import WebRoot
from sickchill.views.routes import Route


@Route("/errorlogs(/?.*)", name="logs:error")
class ErrorLogs(WebRoot):
    def __ErrorLogsMenu(self, level):
        menu = [
            {
                "title": _("Clear Errors"),
                "path": "errorlogs/clearerrors/",
                "requires": self.haveErrors() and level == logger.ERROR,
                "icon": "ui-icon ui-icon-trash",
            },
            {
                "title": _("Clear Warnings"),
                "path": f"errorlogs/clearerrors/?level={logger.WARNING}",
                "requires": self.haveWarnings() and level == logger.WARNING,
                "icon": "ui-icon ui-icon-trash",
            },
        ]

        return menu

    @addslash
    def index(self):
        level = try_int(self.get_query_argument("level", str(logger.ERROR)), logger.ERROR)

        t = PageTemplate(rh=self, filename="errorlogs.html")
        return t.render(
            header=_("Logs &amp; Errors"),
            title=_("Logs &amp; Errors"),
            topmenu="system",
            submenu=self.__ErrorLogsMenu(level),
            logLevel=level,
            controller="errorlogs",
            action="index",
        )

    @staticmethod
    def haveErrors():
        return WebErrorViewer.have_errors()

    @staticmethod
    def haveWarnings():
        return WebErrorViewer.have_warnings()

    def clearerrors(self):
        level = try_int(self.get_query_argument("level", str(logger.ERROR)), logger.ERROR)
        WebErrorViewer.clear(level)
        return self.redirect("/errorlogs/viewlog/")

    def viewlog(self):
        min_level = try_int(self.get_body_argument("min_level", str(logger.INFO)), logger.INFO)
        log_filter = self.get_body_argument("log_filter", "<NONE>")
        log_search = self.get_body_argument("log_search", "")
        max_lines = try_int(self.get_body_argument("max_lines", str(500)), 500)
        if max_lines < 1:
            max_lines = 500
        max_lines = min(max_lines, 5000)
        since = (self.get_body_argument("since", "") or "").strip() or None
        data = sickchill.logger.log_data(min_level, log_filter, log_search, max_lines, since)

        if self.get_body_argument("log_only", None):
            # The page's live update and filter changes only replace the log text. Rendering the
            # whole page for them (every 500 ms while live) also re-ran every query the layout
            # makes, such as the footer statistics.
            # Plain text, not HTML: log lines can hold outside text (release names, titles), and
            # the page inserts this with .text(), so markup is shown as written, never run.
            self.set_header("Content-Type", "text/plain; charset=UTF-8")
            return "".join(data)

        log_lines = []
        for entry in data:
            log_lines.extend(entry.rstrip("\n").split("\n"))

        t = PageTemplate(rh=self, filename="viewlogs.html")
        return t.render(
            header=_("Log File"),
            title=_("Logs"),
            topmenu="system",
            log_lines=log_lines,
            min_level=min_level,
            log_filter=log_filter,
            log_search=log_search,
            max_lines=max_lines,
            controller="errorlogs",
            action="viewlogs",
        )
