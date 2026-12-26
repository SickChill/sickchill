import json
import os
import threading
from datetime import datetime, time as dt_time, timedelta
from inspect import Parameter, signature
from mimetypes import guess_type

import sickchill.start
from sickchill import db, logger, settings
from sickchill.helper import config, helpers, ui
from sickchill.helper.common import try_int
from sickchill.helper.network_timezones import sc_now, sc_timezone, sc_today
from sickchill.init_helpers import check_installed, locale_dir
from sickchill.services.ui.auth import request_is_allowed
from sickchill.show.ComingEpisodes import ComingEpisodes
from sickchill.views.api.webapi import function_mapper
from sickchill.views.common import Backtrace, PageTemplate
from sickchill.views.http import BaseHandler as HTTPBase, HTTPError, authenticated
from sickchill.views.routes import Route


class BaseHandler(HTTPBase):
    def get_current_user(self):
        if isinstance(self, UI):
            return True

        request = self.request
        cookies = request.cookies
        headers = request.headers
        return request_is_allowed(
            cookie_value=cookies.get("sickchill_user") if cookies is not None else None,
            authorization=headers.get("Authorization") if headers is not None else None,
            remote_ip=getattr(request, "remote_ip", None),
            cf_cookie=cookies.get("CF_Authorization") if cookies is not None else None,
            cf_assertion=headers.get("Cf-Access-Jwt-Assertion") if headers is not None else None,
        )

    def get_user_locale(self):
        return settings.GUI_LANG or None


def webserver_thread_name(handler) -> str:
    """Page name written to the log. The pool's ``_0`` suffix is not part of the filter."""
    return f"WEBSERVER-{type(handler).__name__.upper()}"


class WebHandler(BaseHandler):
    def _client_disconnected(self) -> bool:
        """True if the browser already closed the request (navigate away, AJAX abort, etc.)."""
        if getattr(self, "_finished", False):
            return True
        try:
            connection = getattr(self.request, "connection", None)
            if connection is None:
                return True
            stream = getattr(connection, "stream", None)
            if stream is not None and stream.closed():
                return True
        except Exception:
            return True
        return False

    @staticmethod
    def _summarize_finish_result(results) -> str:
        """Short description of a finish payload for logs (avoid dumping full HTML pages)."""
        if results is None:
            return "None"
        if isinstance(results, (bytes, bytearray)):
            return f"<{type(results).__name__} len={len(results)}>"
        if isinstance(results, str):
            if results.lstrip().startswith("<!") or "<html" in results[:200].lower():
                return f"<html page len={len(results)}>"
            if len(results) > 200:
                return f"<str len={len(results)} prefix={results[:80]!r}…>"
            return repr(results)
        try:
            return f"<{type(results).__name__}>"
        except Exception:
            return "<unprintable>"

    @authenticated
    def get(self, route, *_args, **_kwargs):
        try:
            # route -> method obj
            route = (route or "").strip("/").replace(".", "_").replace("-", "_") or "index"
            if hasattr(self, route):
                method = getattr(self, route)
            else:
                message = ("404", "Could not find the page you requested")
                ui.notifications.error(*message)
                logger.info(", ".join(message))
                helpers.add_site_message(", ".join(message), tag=message[0])
                return self.redirect("/home/")

            sig = signature(method)
            # Warn only for *args/**kwargs or required params (legacy kwargs injection).
            # Skip optional params used for in-process flags (e.g. editShow(direct_call=False)).
            if settings.DEVELOPER:
                needs_update = any(p.kind in (Parameter.VAR_POSITIONAL, Parameter.VAR_KEYWORD) or p.default is Parameter.empty for p in sig.parameters.values())
                if needs_update:
                    logger.debug(f"{route} has signature {sig} and needs updated to use get_*_argument to properly decode and sanitize argument values")

            results = self.async_call(method, len(sig.parameters))

            # Client often disconnects during long work (refresh, search abort, leave page).
            if self._client_disconnected():
                self._auto_finish = False
                if settings.DEVELOPER:
                    logger.debug(f"Skipping finish for '{route}': client already disconnected; result {self._summarize_finish_result(results)}")
                return

            try:
                if results is None:
                    self.finish()
                else:
                    self.finish(results)
            except Exception as error:
                if settings.DEVELOPER:
                    logger.debug(f"self.finish exception {error}, result {self._summarize_finish_result(results)} (route '{route}')")
                else:
                    logger.debug(f"self.finish exception {error}")
        except AttributeError:
            logger.debug(f"Failed doing webui request '{route}'", exc_info=True)
            raise HTTPError(404)

    def async_call(self, function, needs_params):
        threading.current_thread().name = webserver_thread_name(self)
        try:
            # TODO: Make all routes use get_*_argument so argument handling stays in one place, separate post and get, and get rid of this
            # TODO: Until the new web interface is ready, we should also make each route asynchronous and yield back the result.
            # nonsense loop so we can just yield the method directly

            if not needs_params:
                return function()

            if self.request.method == "POST":
                method_argument = self.get_body_argument
                method_arguments = self.get_body_arguments
            elif self.request.method == "GET":
                method_argument = self.get_query_argument
                method_arguments = self.get_query_arguments
            else:
                method_argument = self.get_argument
                method_arguments = self.get_arguments

            kwargs = {}
            for arg, value in self.request.arguments.items():
                if isinstance(value, str):
                    kwargs[arg] = method_argument(arg)
                elif isinstance(value, list):
                    if len(value) == 1:
                        kwargs[arg] = method_argument(arg)
                    else:
                        kwargs[arg] = method_arguments(arg)
                else:
                    raise Exception
            return function(**kwargs)
        except TypeError:
            return function()
        except HTTPError:
            raise
        except Exception as error:
            return WebRoot(application=self.application, request=self.request).print_traceback(error=error, **self.request.arguments)

    # post uses get method
    post = get


@Route("(.*)(/?)", name="index")
class WebRoot(WebHandler):
    def print_traceback(self, error, *args, **kwargs):
        logger.info(f"A template error occurred: {error}", stack_info=True, exc_info=True)
        logger.debug(f"args: {args}, kwargs: {kwargs}")
        t = PageTemplate(rh=self, filename="500.html")
        kwargs["backtrace"] = Backtrace(error)
        return t.render(*args, **kwargs)

    def index(self):
        return self.redirect("/" + settings.DEFAULT_PAGE + "/")

    def robots_txt(self):
        """Keep web crawlers out"""
        self.set_header("Content-Type", "text/plain")
        return "User-agent: *\nDisallow: /"

    def apibuilder(self):
        if len(settings.API_KEY) == 32:
            apikey = settings.API_KEY
        else:
            apikey = _("API Key not generated")

        t = PageTemplate(rh=self, filename="apiBuilder.html")
        return t.render(
            title=_("API Builder"),
            header=_("API Builder"),
            shows=settings.show_list,
            episodes={},
            apikey=apikey,
            commands=function_mapper,
        )

    def apibuilder_episodes(self, showid=None):
        """Return season/episode lists for one show so API Builder can fill its dropdowns on demand."""
        self.set_header("Content-Type", "application/json")
        showid = try_int(showid if showid is not None else self.get_query_argument("showid", default=None), None)
        episodes = {}
        if showid:
            results = db.DBConnection(row_type="dict").try_select(
                "SELECT episode, season FROM tv_episodes WHERE showid = ? ORDER BY season, episode",
                [showid],
            )
            if results is None:
                self.set_status(503)
                return json.dumps(episodes)
            for result in results:
                episodes.setdefault(result["season"], []).append(result["episode"])
        return json.dumps(episodes)

    def setHomeLayout(self):
        layout = self.get_query_argument("layout")
        if layout not in ("poster", "small", "banner", "simple", "coverflow"):
            layout = "poster"

        settings.HOME_LAYOUT = layout
        # Don't redirect to default page so user can see new layout
        return self.redirect("/home/")

    def setPosterSortBy(self):
        sort = self.get_query_argument("sort")
        if sort not in ("name", "date", "network", "progress", "status"):
            sort = "name"

        settings.POSTER_SORTBY = sort
        sickchill.start.save_config()

    def setPosterSortDir(self):
        direction = self.get_query_argument("direction")

        settings.POSTER_SORTDIR = int(direction)
        sickchill.start.save_config()

    def setHistoryLayout(self):
        layout = self.get_query_argument("layout")
        if layout not in ("compact", "detailed"):
            layout = "detailed"

        settings.HISTORY_LAYOUT = layout

        return self.redirect("/history/")

    def toggleDisplayShowSpecials(self):
        show = self.get_query_argument("show")
        settings.DISPLAY_SHOW_SPECIALS = not settings.DISPLAY_SHOW_SPECIALS

        return self.redirect("/home/displayShow?show=" + show)

    def setScheduleLayout(self):
        layout = self.get_query_argument("layout")
        if layout not in ("poster", "banner", "list", "calendar"):
            layout = "banner"

        if layout == "calendar":
            settings.COMING_EPS_SORT = "date"

        settings.COMING_EPS_LAYOUT = layout

        return self.redirect("/schedule/")

    def toggleScheduleDisplayPaused(self):
        settings.COMING_EPS_DISPLAY_PAUSED = not settings.COMING_EPS_DISPLAY_PAUSED

        return self.redirect("/schedule/")

    def toggleScheduleDisplaySnatched(self):
        settings.COMING_EPS_DISPLAY_SNATCHED = not settings.COMING_EPS_DISPLAY_SNATCHED

        return self.redirect("/schedule/")

    def setScheduleSort(self):
        sort = self.get_query_argument("sort")
        if sort not in ("date", "network", "show") or settings.COMING_EPS_LAYOUT == "calendar":
            sort = "date"

        settings.COMING_EPS_SORT = sort

        return self.redirect("/schedule/")

    def schedule(self):
        layout = self.get_query_argument("layout", settings.COMING_EPS_LAYOUT)
        next_week = sc_today() + timedelta(days=7)
        next_week1 = datetime.combine(next_week, dt_time.min, tzinfo=sc_timezone)
        results = ComingEpisodes.get_coming_episodes(ComingEpisodes.categories, settings.COMING_EPS_SORT, False)
        today = sc_now()

        # Allow local overriding of layout parameter
        if layout not in ("poster", "banner", "list", "calendar"):
            layout = settings.COMING_EPS_LAYOUT

        t = PageTemplate(rh=self, filename="schedule.html")
        return t.render(
            next_week=next_week1,
            today=today,
            results=results,
            layout=layout,
            title=_("Schedule"),
            header=_("Schedule"),
            topmenu="schedule",
            controller="schedule",
            action="index",
        )


@Route("/ui(/?.*)", name="ui")
class UI(WebRoot):
    def locale_json(self):
        lang = self.get_query_argument("lang")
        """ Get /locale/{lang_code}/LC_MESSAGES/messages.json """
        locale_file = os.path.normpath(f"{locale_dir}/{lang}/LC_MESSAGES/messages.json")

        if os.path.isfile(locale_file):
            self.set_header("Content-Type", "application/json")
            self.set_header("Cache-Control", "public, max-age=86400")
            with open(locale_file) as content:
                return content.read()
        else:
            self.set_status(204)  # "No Content"
            return None

    def add_message(self):
        title = self.get_argument("title")
        message = self.get_argument("message")
        success = config.checkbox_to_value(self.get_argument("success"))

        if title and message:
            if success:
                ui.notifications.message(title, message)
            else:
                ui.notifications.error(title, message)
            return

        ui.notifications.message(_("Test 1"), _("This is test number 1"))
        ui.notifications.error(_("Test 2"), _("This is test number 2"))

        return "ok"

    def get_messages(self):
        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
        self.set_header("Content-Type", "application/json")
        notifications = ui.notifications.get_notifications(self.request.remote_ip)
        messages = {}
        for index, cur_notification in enumerate(notifications, 1):
            messages[f"notification-{index}"] = {
                "hash": hash(cur_notification),
                "title": cur_notification.title,
                "message": cur_notification.message,
                "type": cur_notification.type,
            }

        return json.dumps(messages)

    def set_site_message(self):
        message = self.get_body_argument("message", None)
        tag = self.get_body_argument("tag", None)
        level = self.get_body_argument("level")
        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
        if message:
            helpers.add_site_message(message, tag=tag, level=level)
        else:
            if self.get_current_user() and not (check_installed() or settings.DEVELOPER):
                message = _("SickChill no longer is supported unless installed with pip or poetry. Source and git installs are for experienced users only")
                helpers.add_site_message(message, tag="not_installed")

        return settings.SITE_MESSAGES

    def get_site_messages(self):
        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
        return settings.SITE_MESSAGES

    def dismiss_site_message(self):
        index = self.get_argument("index")
        self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
        helpers.remove_site_message(key=index)
        return settings.SITE_MESSAGES

    def sickchill_background(self):
        if settings.SICKCHILL_BACKGROUND_PATH and os.path.isfile(settings.SICKCHILL_BACKGROUND_PATH):
            self.set_header("Content-Type", guess_type(settings.SICKCHILL_BACKGROUND_PATH)[0])
            with open(settings.SICKCHILL_BACKGROUND_PATH, "rb") as content:
                return content.read()
        return None

    def custom_css(self):
        if settings.CUSTOM_CSS_PATH and os.path.isfile(settings.CUSTOM_CSS_PATH):
            self.set_header("Content-Type", "text/css")
            with open(settings.CUSTOM_CSS_PATH) as content:
                return content.read()
        return None
