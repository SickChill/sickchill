"""Request helpers that used to come from Tornado.

Handlers keep calling ``get_argument``, ``redirect``, ``finish``, and
``set_secure_cookie``. This module implements those calls on top of a
Flask request. It does not listen on a port.
"""

from __future__ import annotations

import builtins
import functools
import hashlib
import http.cookies
import json
import os
import re
import stat
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from urllib.parse import quote, urljoin

from sickchill import logger, settings
from sickchill.helper.signed_cookie import create_signed_value, decode_signed_value

_MISSING = object()
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0e-\x1f]")
_MAX_VERSION_BYTES = 64 * 1024 * 1024


@functools.lru_cache(maxsize=256)
def _static_digest(full: str, mtime_ns: int, size: int) -> str:
    """SHA-512 of one file. The key includes mtime and size so a replacement misses."""
    del mtime_ns
    digest = hashlib.sha512()
    read = 0
    with open(full, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            read += len(chunk)
    if read != size:
        raise OSError(full)
    return digest.hexdigest()


def _text(message: str) -> str:
    fn = getattr(builtins, "_", None)
    if callable(fn):
        return fn(message)
    return message


class HTTPError(Exception):
    """HTTP failure. ``status_code`` is what the dispatcher writes."""

    def __init__(self, status_code: int, log_message: str | None = None, *args, reason: str | None = None):
        self.status_code = status_code
        self.log_message = log_message
        self.reason = reason
        if log_message and args:
            self.log_message = log_message % args
        super().__init__(self.log_message or str(status_code))


class MissingArgumentError(HTTPError):
    """Raised when a required query or body argument is absent."""

    def __init__(self, arg_name: str) -> None:
        super().__init__(400, "Missing argument %s", arg_name)
        self.arg_name = arg_name


class _Stream:
    def closed(self) -> bool:
        return False


class _Connection:
    """Stand-in so ``_client_disconnected`` does not treat every request as gone."""

    def __init__(self) -> None:
        self.stream = _Stream()


class Request:
    """The fields handlers read from ``self.request``."""

    def __init__(self) -> None:
        self.method = "GET"
        self.path = "/"
        self.query = ""
        self.uri = "/"
        self.protocol = "http"
        self.host = "localhost"
        self.remote_ip = "127.0.0.1"
        self.headers = {}
        self.cookies = {}
        self.arguments: dict = {}
        self.query_arguments: dict = {}
        self.body_arguments: dict = {}
        self.files: dict = {}
        self.connection = _Connection()


def _lists(multi) -> dict:
    found = {}
    if not multi:
        return found
    for key in multi:
        found[key] = [value for value in multi.getlist(key)]
    return found


def request_from_flask(flask_request) -> Request:
    """Copy the active Flask request into the handler request object."""
    req = Request()
    req.method = flask_request.method
    req.path = flask_request.path or "/"
    req.query = flask_request.query_string.decode("utf-8", "replace")
    req.uri = req.path if not req.query else f"{req.path}?{req.query}"
    req.protocol = flask_request.scheme or "http"
    req.host = flask_request.host or "localhost"
    req.remote_ip = flask_request.remote_addr or "127.0.0.1"
    req.headers = flask_request.headers
    req.cookies = flask_request.cookies
    req.query_arguments = _lists(flask_request.args)
    req.body_arguments = _lists(flask_request.form)
    combined: dict = {}
    for source in (req.query_arguments, req.body_arguments):
        for key, values in source.items():
            combined.setdefault(key, []).extend(values)
    req.arguments = combined
    files = {}
    if flask_request.files:
        for name in flask_request.files:
            files[name] = []
            for storage in flask_request.files.getlist(name):
                files[name].append(
                    {
                        "filename": storage.filename,
                        "body": storage.read(),
                        "content_type": storage.content_type or "",
                    }
                )
    req.files = files
    return req


def authenticated(method):
    """Redirect anonymous browser requests to the login page. POST gets 403."""

    def wrapper(self, *args, **kwargs):
        if not self.current_user:
            if self.request.method in ("GET", "HEAD"):
                url = self.get_login_url()
                if "?" not in url:
                    url += "?" + "next=" + quote(self.request.uri or "/", safe="")
                self.redirect(url)
                return None
            raise HTTPError(403)
        return method(self, *args, **kwargs)

    wrapper.__wrapped__ = method
    wrapper.__name__ = method.__name__
    return wrapper


def addslash(method):
    """Send GET/HEAD without a trailing slash to the slashed path."""

    def wrapper(self, *args, **kwargs):
        if not self.request.path.endswith("/"):
            if self.request.method in ("GET", "HEAD"):
                uri = self.request.path + "/"
                if uri.startswith("//"):
                    raise HTTPError(403, "cannot redirect path with two initial slashes")
                if self.request.query:
                    uri += "?" + self.request.query
                self.redirect(uri, permanent=True)
                return None
            raise HTTPError(404)
        return method(self, *args, **kwargs)

    wrapper.__wrapped__ = method
    wrapper.__name__ = method.__name__
    return wrapper


def _contained(root: str, relative: str) -> str:
    """Return ``relative`` joined under ``root``, or raise 403.

    ``realpath`` follows links, so a symlink inside the root cannot point at a file outside it.
    """
    relative = relative.replace("\\", "/").lstrip("/")
    if relative.startswith("/") or any(part == ".." for part in relative.split("/")):
        raise HTTPError(403)
    root_abs = os.path.realpath(root)
    full = os.path.realpath(os.path.join(root_abs, relative))
    if not full.startswith(root_abs + os.sep):
        raise HTTPError(403)
    return full


def static_version(path: str) -> str | None:
    """SHA-512 of a static file, matching Tornado's ``?v=`` query."""
    gui = os.path.join(settings.PROG_DIR, "gui", settings.GUI_NAME or "slick")
    relative = path.replace("\\", "/").lstrip("/")
    cache_prefix = "cache/images/"
    if relative.startswith(cache_prefix):
        root = os.path.join(settings.CACHE_DIR, "images")
        relative = relative[len(cache_prefix) :]
    else:
        root = gui
    try:
        full = _contained(root, relative)
    except HTTPError:
        raise
    if not os.path.isfile(full):
        return None
    try:
        info = os.stat(full)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_VERSION_BYTES:
        return None
    try:
        return _static_digest(full, info.st_mtime_ns, info.st_size)
    except OSError:
        return None


class BaseHandler:
    """Shared handler state. ``ApiCall`` does not call this constructor."""

    def __init__(self, application=None, request=None):
        self.application = application if application is not None else {}
        self.request = request if request is not None else Request()
        self.path_kwargs: dict = {}
        self._chunks: list[bytes] = []
        self._status = 200
        self._headers: dict[str, str] = {}
        self._new_cookie = http.cookies.SimpleCookie()
        self._finished = False
        self._headers_written = False
        self._auto_finish = True
        self._user_loaded = False
        self._current_user = None
        self.page_load_start_time = datetime.now(UTC).timestamp()

    @property
    def settings(self):
        if isinstance(self.application, dict):
            return self.application
        return {}

    def initialize(self):
        self.page_load_start_time = datetime.now(UTC).timestamp()

    def set_default_headers(self):
        self.set_header("X-Robots-Tag", "noindex")

    def set_status(self, status_code: int, reason=None):
        self._status = int(status_code)

    def set_header(self, name: str, value) -> None:
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        text = str(value)
        if "\n" in text or "\r" in text:
            raise ValueError(f"Unsafe header value {text!r}")
        self._headers[str(name)] = text

    def get_login_url(self) -> str:
        return f"{settings.WEB_ROOT or ''}/login/"

    def redirect(self, url, permanent=False, status=None):
        """Record a redirect. The dispatcher finishes the response."""
        if settings.WEB_ROOT and not url.startswith(settings.WEB_ROOT):
            url = settings.WEB_ROOT + url
        elif not settings.WEB_ROOT and not url.startswith(("http://", "https://", "/")):
            url = "/" + url
        if self._headers_written:
            raise Exception("Cannot redirect after headers have been written")
        if status is None:
            status = 301 if permanent else 302
        self.set_status(int(status))
        self.set_header("Location", urljoin(self.request.uri or "/", url))

    def write(self, chunk) -> None:
        if self._finished:
            raise RuntimeError("Cannot write() after finish()")
        if isinstance(chunk, dict):
            chunk = json.dumps(chunk)
            if "Content-Type" not in self._headers:
                self.set_header("Content-Type", "application/json")
        if isinstance(chunk, str):
            data = chunk.encode("utf-8")
        elif isinstance(chunk, (bytes, bytearray)):
            data = bytes(chunk)
        elif chunk is None:
            return
        else:
            data = str(chunk).encode("utf-8")
        self._chunks.append(data)

    def finish(self, chunk=None) -> None:
        if self._finished:
            return
        if chunk is not None:
            self.write(chunk)
        if self._status != 204 and "Content-Type" not in self._headers:
            self.set_header("Content-Type", "text/html; charset=UTF-8")
        self._finished = True
        self._headers_written = True

    def write_error(self, status_code, **kwargs):
        self.set_status(status_code)
        if status_code == 404:
            rel = self.request.path or self.request.uri or ""
            root = settings.WEB_ROOT or ""
            if root and rel.startswith(root):
                rel = rel[len(root) :]
            rel = rel.lstrip("/")
            if not rel.startswith("api"):
                try:
                    from sickchill.views.common import PageTemplate

                    page = PageTemplate(rh=self, filename="404.html")
                    self.finish(page.render(title="404", header=_text("Oops: 404 Not Found")))
                except Exception as error:
                    logger.info(f"A mako render error occurred: {error}")
                    self.finish("<html><title>404</title><body>404</body></html>")
                return
            self.finish(_text("Wrong API key used"))
            return

        exc_info = kwargs.get("exc_info")
        if self.settings.get("debug") and exc_info:
            import traceback

            trace_info = "".join(f"{line}<br>" for line in traceback.format_exception(*exc_info))
            error = exc_info[1]
            self.set_header("Content-Type", "text/html")
            self.finish(f"<html><title>{error}</title><body><h2>Error</h2><p>{error}</p><h2>Traceback</h2><p>{trace_info}</p></body></html>")
            return

        import http.client

        reason = http.client.responses.get(status_code, "Error")
        self.set_header("Content-Type", "text/html; charset=UTF-8")
        self.finish(f"<html><title>{status_code}: {reason}</title><body>{status_code}: {reason}</body></html>")

    def decode_argument(self, value, name=None) -> str:
        if isinstance(value, bytes):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError as error:
                raise HTTPError(400, "Invalid unicode in %s", name or "argument") from error
        text = _CONTROL_CHARS.sub(" ", str(value))
        return text

    def _get_arguments(self, name, source, strip=True) -> list:
        values = []
        for value in source.get(name, []):
            text = self.decode_argument(value, name=name)
            if strip:
                text = text.strip()
            values.append(text)
        return values

    def _get_argument(self, name, default, source, strip=True):
        args = self._get_arguments(name, source, strip=strip)
        if not args:
            if default is _MISSING:
                raise MissingArgumentError(name)
            return default
        return args[-1]

    def get_argument(self, name, default=_MISSING, strip=True):
        return self._get_argument(name, default, self.request.arguments, strip)

    def get_arguments(self, name, strip=True) -> list:
        return self._get_arguments(name, self.request.arguments, strip)

    def get_query_argument(self, name, default=_MISSING, strip=True):
        return self._get_argument(name, default, self.request.query_arguments, strip)

    def get_query_arguments(self, name, strip=True) -> list:
        return self._get_arguments(name, self.request.query_arguments, strip)

    def get_body_argument(self, name, default=_MISSING, strip=True):
        return self._get_argument(name, default, self.request.body_arguments, strip)

    def get_body_arguments(self, name, strip=True) -> list:
        return self._get_arguments(name, self.request.body_arguments, strip)

    def get_cookie(self, name, default=None):
        if self.request.cookies is None:
            return default
        return self.request.cookies.get(name, default)

    def get_signed_cookie(self, name, value=None, max_age_days=31):
        if value is None:
            value = self.get_cookie(name)
        return decode_signed_value(settings.WEB_COOKIE_SECRET, name, value, max_age_days=max_age_days)

    def set_cookie(self, name, value, domain=None, expires=None, path="/", expires_days=None, **kwargs):
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        if name in self._new_cookie:
            del self._new_cookie[name]
        self._new_cookie[name] = str(value)
        morsel = self._new_cookie[name]
        if domain:
            morsel["domain"] = domain
        if expires_days is not None and not expires:
            expires = datetime.now(UTC) + timedelta(days=expires_days)
        if expires:
            morsel["expires"] = format_datetime(expires, usegmt=True)
        if path:
            morsel["path"] = path
        if kwargs.get("httponly"):
            morsel["httponly"] = True
        if kwargs.get("secure"):
            morsel["secure"] = True
        samesite = kwargs.get("samesite")
        if samesite:
            morsel["samesite"] = samesite

    def set_secure_cookie(self, name, value, expires_days=30, **kwargs):
        signed = create_signed_value(settings.WEB_COOKIE_SECRET, name, value)
        self.set_cookie(name, signed, expires_days=expires_days, **kwargs)

    def clear_cookie(self, name, path="/", **kwargs):
        expires = datetime.now(UTC) - timedelta(days=365)
        self.set_cookie(name, "", expires=expires, path=path)

    def get_current_user(self):
        return None

    @property
    def current_user(self):
        if not self._user_loaded:
            self._current_user = self.get_current_user()
            self._user_loaded = True
        return self._current_user

    def static_url(self, path, include_host=None, include_version=True, **kwargs) -> str:
        prefix = (settings.WEB_ROOT or "") + "/"
        url = prefix + path
        if include_version:
            version = static_version(path)
            if version:
                url = f"{url}?v={version}"
        if include_host:
            url = f"{self.request.protocol}://{self.request.host}{url}"
        return url

    def reverse_url(self, name, *args):
        from sickchill.views.dispatch import reverse_url

        return reverse_url(name, *args)
