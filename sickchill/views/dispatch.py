"""Match the old Tornado URLs and call the existing handler methods.

Import ``sickchill.start`` before ``sickchill.views``. The views package
registers ``@Route`` handlers as a side effect, and it imports config
code that expects start to already be loaded.
"""

from __future__ import annotations

import builtins
import os
import re
import threading
from urllib.parse import quote

from flask import Response, redirect, request, send_file

import sickchill.start  # noqa: F401
from sickchill import logger, settings
from sickchill.views.http import BaseHandler, HTTPError, MissingArgumentError, request_from_flask

_NAMED = re.compile(r"\(\?P<")
_STATIC_CACHE_CONTROL = "public, max-age=31536000"
# key: (WEB_ROOT, API_KEY, Route.routes identity, route count). value: compiled routes.
# Replaced as one dict under the lock, so a new API key is never served with the previous routes.
_route_lock = threading.Lock()
_route_cache: dict = {"key": None, "routes": None}


def _text(message: str) -> str:
    fn = getattr(builtins, "_", None)
    if callable(fn):
        return fn(message)
    return message


def _root() -> str:
    root = settings.WEB_ROOT or ""
    if root and not root.startswith("/"):
        root = "/" + root.strip("/")
    return root.rstrip("/") if root != "/" else ""


def _relative(path: str) -> str:
    root = _root()
    if root and path.startswith(root):
        path = path[len(root) :] or "/"
    return path


def _routes(api_key: str, root: str):
    """Fixed routes first, then ``@Route`` handlers in match order.

    ``Route.routes`` is registration order. Tornado reversed that list
    once, so the last registered handler matched first. This copies and
    reverses. It does not call ``get_routes()``, which reversed in place.
    ``api_key`` and ``root`` are the values stored in the cache key.
    """
    from sickchill.views import CalendarHandler, LoginHandler, LogoutHandler, MoviesHandler
    from sickchill.views.api import ApiHandler, KeyHandler
    from sickchill.views.routes import Route

    root = re.escape(root)
    specs = []
    # An empty key would make `/api/(/?.*)` match every API path, including `/api/uix`.
    if api_key:
        specs.append((rf"{root}/api/{re.escape(api_key)}(/?.*)", ApiHandler, "api"))
    specs.extend(
        [
            (rf"{root}/getkey(/?.*)", KeyHandler, "get_api_key"),
            (rf"{root}/login(/?)", LoginHandler, "login"),
            (rf"{root}/logout(/?)", LogoutHandler, "logout"),
            (rf"{root}/calendar/?", CalendarHandler, "calendar"),
            (rf"{root}/movies/(?P<route>details)/(?P<slug>.*)/", MoviesHandler, "movies-details"),
            (rf"{root}/movies/(?P<route>remove)/(?P<pk>.*)/", MoviesHandler, "movies-remove"),
            (rf"{root}/movies/(?P<route>add)/", MoviesHandler, "movies-add"),
            (rf"{root}/movies/(?P<route>search)/", MoviesHandler, "movies-search"),
            (rf"{root}/movies/(?P<route>list)/", MoviesHandler, "movies-list"),
            (rf"{root}/movies/(.*)", MoviesHandler, "movies"),
        ]
    )
    for uri, handler, name in reversed(Route.routes):
        if handler is None:
            continue
        specs.append((root + uri, handler, name))
    return specs


def _compiled_routes():
    """Compile each route once. Rebuild when the root, API key, or route list changes."""
    from sickchill.views.routes import Route

    global _route_cache
    with _route_lock:
        root = _root()
        api_key = settings.API_KEY or ""
        key = (root, api_key, id(Route.routes), len(Route.routes))
        cache = _route_cache
        cached = cache["routes"]
        if cached is not None and cache["key"] == key:
            return cached
        compiled = []
        for pattern, handler, name in _routes(api_key, root):
            regex = re.compile(pattern if pattern.endswith("$") else pattern + "$")
            compiled.append((pattern, regex, handler, name))
        _route_cache = {"key": key, "routes": compiled}
        return compiled


def _find_groups(pattern: str, compiled=None):
    """Tornado ``PathMatches._find_groups`` for the patterns this app uses."""
    pattern = pattern.removeprefix("^")
    pattern = pattern.removesuffix("$")
    # ``reverse_url`` passes the regex compiled for matching, so a second request does not compile again.
    if compiled is None:
        compiled = re.compile(pattern + "$")
    if compiled.groups != pattern.count("("):
        return None, None
    pieces = []
    for fragment in pattern.split("("):
        if ")" in fragment:
            paren = fragment.index(")")
            pieces.append("%s" + _unescape(fragment[paren + 1 :]))
        else:
            pieces.append(_unescape(fragment))
    return "".join(pieces), compiled.groups


def _unescape(fragment: str) -> str:
    out = []
    index = 0
    while index < len(fragment):
        char = fragment[index]
        if char == "\\":
            if index + 1 >= len(fragment):
                raise ValueError(fragment)
            out.append(fragment[index + 1])
            index += 2
            continue
        if char in "[]{}?*+|^$":
            raise ValueError(fragment)
        out.append(char)
        index += 1
    return "".join(out)


def reverse_url(name: str, *args) -> str:
    for pattern, _regex, _handler, route_name in _compiled_routes():
        if route_name != name:
            continue
        try:
            path, count = _find_groups(pattern if pattern.endswith("$") else pattern + "$", _regex)
        except ValueError as error:
            raise ValueError(f"Cannot reverse url regex {pattern}") from error
        if path is None:
            raise ValueError(f"Cannot reverse url regex {pattern}")
        if len(args) != (count or 0):
            raise ValueError("required number of arguments not found")
        quoted = [quote(str(arg), safe="") for arg in args]
        if not quoted:
            return path
        return path % tuple(quoted)
    raise KeyError(name)


def _contained(root: str, relative: str) -> str:
    """Return ``relative`` joined under ``root``, or raise 403.

    ``realpath`` follows links, so a symlink inside the root cannot point at a file outside it.
    """
    relative = relative.replace("\\", "/")
    if relative.startswith("/") or any(part == ".." for part in relative.split("/")):
        raise HTTPError(403)
    root_abs = os.path.realpath(root)
    full = os.path.realpath(os.path.join(root_abs, relative))
    if not full.startswith(root_abs + os.sep):
        raise HTTPError(403)
    return full


def _static_target(path: str):
    rel = _relative(path)
    gui = os.path.join(settings.PROG_DIR, "gui", settings.GUI_NAME or "slick")
    if rel == "/favicon.ico":
        return os.path.join(gui, "images", "ico"), "favicon.ico"
    prefixes = (
        ("/images/", os.path.join(gui, "images")),
        ("/css/", os.path.join(gui, "css")),
        ("/js/", os.path.join(gui, "js")),
        ("/fonts/", os.path.join(gui, "fonts")),
        ("/cache/images/", os.path.join(settings.CACHE_DIR, "images")),
    )
    for prefix, directory in prefixes:
        if rel.startswith(prefix):
            return directory, rel[len(prefix) :]
    return None


def _static_response(path: str):
    target = _static_target(path)
    if target is None:
        return None
    directory, name = target
    if not name:
        return Response("404", status=404, mimetype="text/html")
    full = _contained(directory, name)
    if not os.path.isfile(full):
        return Response("404", status=404, mimetype="text/html")
    response = send_file(full)
    # ``?v=`` is the file digest. A replaced image gets a new digest, so the browser
    # fetches it. Unversioned files, including custom.css, stay uncached.
    if request.args.get("v"):
        response.headers["Cache-Control"] = _STATIC_CACHE_CONTROL
    return response


def _api_boundary(path: str, prefix: str) -> bool:
    """True for the prefix itself or a path under it, not for a longer first segment."""
    return path == prefix or path.startswith(prefix + "/")


def _wrong_api_key(path: str) -> bool:
    rel = _relative(path)
    if not rel.startswith("/api/"):
        return False
    if _api_boundary(rel, "/api/ui") or _api_boundary(rel, "/api/builder"):
        return False
    key = settings.API_KEY or ""
    if not key:
        return True
    return not _api_boundary(rel, f"/api/{key}")


def _call(handler: BaseHandler, method, args, kwargs):
    try:
        result = method(*args, **kwargs)
    except (MissingArgumentError, HTTPError) as error:
        handler.write_error(error.status_code, exc_info=(type(error), error, error.__traceback__))
        return
    except Exception as error:
        logger.info(f"Web request failed: {error}", exc_info=True)
        handler.write_error(500, exc_info=(type(error), error, error.__traceback__))
        return
    if not handler._finished and handler._auto_finish:
        handler.finish(result)


def _response(handler: BaseHandler) -> Response:
    body = b"".join(handler._chunks)
    resp = Response(body, status=handler._status)
    for key, value in handler._headers.items():
        resp.headers[key] = value
    for morsel in handler._new_cookie.values():
        resp.headers.add("Set-Cookie", morsel.OutputString())
    return resp


def dispatch_request(path=None):
    """Flask view for ``/`` and ``/<path:path>``."""
    del path
    full = request.path or "/"
    try:
        static = _static_response(full)
    except HTTPError as error:
        return Response(str(error.status_code), status=error.status_code, mimetype="text/html")
    if static is not None:
        return static

    root = _root()
    if re.match(rf"{re.escape(root)}/api/builder$", full):
        return redirect(f"{root}/apibuilder/", code=301)

    if _wrong_api_key(full):
        return Response(_text("Wrong API key used"), status=404, mimetype="text/html")

    for _pattern, regex, handler_cls, _name in _compiled_routes():
        match = regex.match(full)
        if match is None:
            continue
        application = {"debug": bool(settings.DEBUG)}
        handler = handler_cls(application, request_from_flask(request))
        if regex.groupindex:
            handler.path_kwargs = dict(match.groupdict())
            args = ()
            kwargs = dict(handler.path_kwargs)
        else:
            handler.path_kwargs = {}
            args = match.groups()
            kwargs = {}
        handler.initialize()
        handler.set_default_headers()
        verb = request.method.lower()
        method = getattr(handler, verb, None)
        if method is None and verb == "head":
            method = getattr(handler, "get", None)
        if method is None:
            handler.set_status(405)
            handler.finish("")
            return _response(handler)
        _call(handler, method, args, kwargs)
        return _response(handler)

    handler = BaseHandler(application={"debug": bool(settings.DEBUG)}, request=request_from_flask(request))
    handler.write_error(404)
    return _response(handler)


def register(app) -> None:
    """Add the legacy catch-all. More specific blueprints stay ahead of it."""
    app.add_url_rule("/", endpoint="legacy-root", view_func=dispatch_request, methods=["GET", "POST", "HEAD"])
    app.add_url_rule("/<path:path>", endpoint="legacy-path", view_func=dispatch_request, methods=["GET", "POST", "HEAD"])
