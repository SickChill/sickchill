"""Render the page templates.

``PageTemplate`` takes a request handler and a ``.html`` filename.
Jinja renders that file.
"""

from __future__ import annotations

import html
import os
import re
import time
import traceback

from sickchill import logger, settings
from sickchill.gui.jinja_pages import UNDEFINED, render_template
from sickchill.helper import helpers
from sickchill.logging.weblog import WebErrorViewer

_LINK = re.compile(r"(https?://[^\s<]*[^\s<.,;:!?])")


def linkify(text, **kwargs):
    """Turn bare URLs into anchors. Text outside each match is escaped."""
    del kwargs
    value = str(text)

    def anchor(url: str) -> str:
        safe = url.replace("&", "&amp;").replace("<", "&lt;").replace('"', "&quot;")
        return f'<a href="{safe}">{safe}</a>'

    pieces = []
    cursor = 0
    for match in _LINK.finditer(value):
        pieces.append(html.escape(value[cursor : match.start()]))
        pieces.append(anchor(match.group(1)))
        cursor = match.end()
    pieces.append(html.escape(value[cursor:]))
    return "".join(pieces)


class Backtrace:
    """The fields ``500.html`` reads from Mako's ``RichTraceback``."""

    def __init__(self, error: BaseException):
        self.errorname = type(error).__name__
        self.message = str(error)
        extracted = traceback.extract_tb(error.__traceback__) if error.__traceback__ else []
        self.traceback = [(frame.filename, frame.lineno, frame.name, frame.line) for frame in extracted]


def _static_url(path, include_version=True):
    del include_version
    return path


def _reverse_url(*args):
    return ""


def default_context(handler=None) -> dict:
    remote = "127.0.0.1"
    current = None
    started = time.time()
    static = _static_url
    reverse = _reverse_url
    if handler is not None:
        current = handler.get_current_user()
        started = handler.page_load_start_time
        static = handler.static_url
        reverse = handler.reverse_url
        request = getattr(handler, "request", None)
        if request is not None and getattr(request, "remote_ip", None):
            remote = request.remote_ip
    return {
        "scRoot": settings.WEB_ROOT,
        "sc_default_page": settings.DEFAULT_PAGE,
        "current_user": current,
        "page_load_start_time": started,
        "static_url": static,
        "reverse_url": reverse,
        "linkify": linkify,
        "error_count": WebErrorViewer.num_errors(),
        "warning_count": WebErrorViewer.num_warnings(),
        "process_id": str(settings.PID),
        "title": "FixME",
        "header": "FixME",
        "topmenu": "FixME",
        "submenu": [],
        "controller": "FixME",
        "action": "FixME",
        "show": UNDEFINED,
        "manage_torrents_url": helpers.manage_torrents_url(),
        "get_current_user": (handler.get_current_user if handler is not None else lambda: None),
        "remote_ip": remote,
    }


class _CompiledTemplate:
    def __init__(self, name: str):
        self.name = name

    def render(self, *args, **kwargs):
        del args
        context = default_context()
        context.update(kwargs)
        return render_template(self.name, context)

    render_unicode = render


class _Lookup:
    def get_template(self, name: str) -> _CompiledTemplate:
        return _CompiledTemplate(name)


def get_lookup():
    """Stand-in for Mako's ``TemplateLookup`` used by the failed-download test."""
    return _Lookup()


class PageTemplate:
    def __init__(self, rh, filename, test_exception: bool = False):
        self.filename = filename
        self.test_exception = test_exception
        self.context = default_context(rh)

    def render(self, *args, **kwargs):
        self.context["mako_load_start_time"] = time.time()
        context = dict(self.context)
        context.update(kwargs)
        try:
            if self.test_exception:
                raise Exception("This is a test Exception")
            return render_template(self.filename, context)
        except Exception as error:
            logger.info(f"A mako render error occurred: {error}")
            context["title"] = "500"
            context["header"] = _("Mako Error")
            context["backtrace"] = Backtrace(error)
            try:
                return render_template("500.html", context)
            except Exception as nested:
                logger.info(f"A mako render error occurred: {nested}")
                return f"Mako Error: {error}"


def gui_directory() -> str:
    return os.path.join(settings.PROG_DIR, "gui", settings.GUI_NAME or "slick")
