"""Flask listener on ``WEB_PORT``.

The socket is bound here. Werkzeug's ``make_server`` is given that file
descriptor so an address already in use is reported by this thread and
does not call ``sys.exit``. ``shutdown`` stops the accept loop and
closes the socket before a restarting process binds the same port.
"""

from __future__ import annotations

import errno
import gzip
import os
import socket
import ssl
import threading
from socket import error as socket_error

from werkzeug.middleware.proxy_fix import ProxyFix

import sickchill.start
from sickchill import logger, settings
from sickchill.helper.helpers import create_https_certificates, generateApiKey

_GZIP_MARKERS = ("text/", "json", "javascript", "xml")
_HANDSHAKE_TIMEOUT = 0.5
# Tornado closed a connection that sent nothing for up to one hour.
# This bounds each socket operation. An active response is not given a shorter deadline.
_REQUEST_TIMEOUT = 3600


def _coding_quality(parameters: list[str]) -> float:
    for parameter in parameters:
        name, separator, raw = parameter.partition("=")
        if separator and name.strip().lower() == "q":
            try:
                return float(raw.strip())
            except ValueError:
                return 0.0
    return 1.0


def _accepts_gzip(header: str) -> bool:
    """True when gzip is acceptable. An explicit ``q=0`` rejects it."""
    gzip_quality = None
    star_quality = 0.0
    saw_star = False
    for part in header.split(","):
        pieces = [piece.strip() for piece in part.split(";") if piece.strip()]
        if not pieces:
            continue
        coding = pieces[0].lower()
        quality = _coding_quality(pieces[1:])
        if coding == "gzip":
            gzip_quality = quality
        elif coding == "*":
            saw_star = True
            star_quality = quality
    if gzip_quality is not None:
        return gzip_quality > 0
    return saw_star and star_quality > 0


def _eligible(headers) -> bool:
    content_type = ""
    encoding = ""
    for key, value in headers:
        lowered = key.lower()
        if lowered == "content-type":
            content_type = value.lower()
        elif lowered == "content-encoding":
            encoding = value.lower()
    if encoding or content_type.startswith("image/"):
        return False
    return any(marker in content_type for marker in _GZIP_MARKERS)


def _ensure_vary(headers: list) -> None:
    indexes = [index for index, (key, _value) in enumerate(headers) if key.lower() == "vary"]
    if not indexes:
        headers.append(("Vary", "Accept-Encoding"))
        return
    present = set()
    for index in indexes:
        present.update(part.strip().lower() for part in headers[index][1].split(",") if part.strip())
    if "*" in present or "accept-encoding" in present:
        return
    key, value = headers[indexes[0]]
    headers[indexes[0]] = (key, f"{value}, Accept-Encoding")


def _limit_request_wait(server) -> None:
    """Stop a client that connects and sends nothing from holding a worker."""
    original = server.process_request_thread

    def process_request_thread(request, client_address):
        try:
            request.settimeout(_REQUEST_TIMEOUT)
        except OSError:
            logger.debug("Could not set the request timeout", exc_info=True)
            try:
                request.close()
            except Exception:
                pass
            return
        return original(request, client_address)

    server.process_request_thread = process_request_thread


class GzipMiddleware:
    """Compress text responses when the browser accepts gzip."""

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        if not _accepts_gzip(environ.get("HTTP_ACCEPT_ENCODING", "")):

            def start(status, headers, exc_info=None):
                copied = list(headers)
                if _eligible(copied):
                    _ensure_vary(copied)
                return start_response(status, copied, exc_info)

            return self.app(environ, start)

        captured = {}

        def capture(status, headers, exc_info=None):
            copied = list(headers)
            captured["status"] = status
            captured["headers"] = copied
            if not _eligible(copied):
                return start_response(status, copied, exc_info)
            return lambda data: None

        iterable = self.app(environ, capture)
        headers = captured.get("headers")
        if not headers or not _eligible(headers):
            # The server owns close() on a response we did not read.
            return iterable

        try:
            body = b"".join(iterable)
        finally:
            close = getattr(iterable, "close", None)
            if close is not None:
                close()

        _ensure_vary(headers)
        if body:
            payload = gzip.compress(body)
            rewritten = [(key, value) for key, value in headers if key.lower() not in {"content-length", "content-encoding"}]
            rewritten.append(("Content-Encoding", "gzip"))
            rewritten.append(("Content-Length", str(len(payload))))
            start_response(captured.get("status", "200 OK"), rewritten)
            return [payload]
        start_response(captured.get("status", "200 OK"), headers)
        return [body]


class SCWebServer(threading.Thread):
    def __init__(self, options=None):
        super().__init__()
        self.daemon = True
        self.alive = True
        self.name = "WEBSERVER"
        self._serving = False
        self._lock = threading.Lock()

        self.options = dict(options or {})

        if "host" in self.options:
            web_host = self.options["host"]
        elif settings.WEB_HOST and settings.WEB_HOST != "0.0.0.0":
            web_host = settings.WEB_HOST
        else:
            web_host = ("0.0.0.0", "")[settings.WEB_IPV6]

        self.options.update(
            {
                "data_root": os.path.join(settings.PROG_DIR, "gui", settings.GUI_NAME),
                "web_root": settings.WEB_ROOT,
                "host": web_host,
                "enable_https": self.options.get("enable_https", settings.ENABLE_HTTPS),
                "handle_reverse_proxy": settings.HANDLE_REVERSE_PROXY,
                "log_dir": (None, settings.LOG_DIR)[settings.WEB_LOG],
            }
        )
        self.options.setdefault("port", settings.WEB_PORT or 8081)

        self.server = None

        if self.options["web_root"]:
            settings.WEB_ROOT = self.options["web_root"] = "/" + self.options["web_root"].strip("/")

        if not settings.API_KEY:
            settings.API_KEY = generateApiKey()
        self.options["api_root"] = f"{settings.WEB_ROOT}/api/{settings.API_KEY}"

        self.enable_https = self.options["enable_https"]
        self.https_cert = self._resolve_path(settings.HTTPS_CERT)
        self.https_key = self._resolve_path(settings.HTTPS_KEY)

        if self.enable_https:
            cert_ready = self.https_cert and os.path.exists(self.https_cert) and self.https_key and os.path.exists(self.https_key)
            if not cert_ready and not create_https_certificates(self.https_cert, self.https_key):
                logger.info("Unable to create CERT/KEY files, disabling HTTPS")
                settings.ENABLE_HTTPS = self.enable_https = False
            if not (self.https_cert and self.https_key and os.path.exists(self.https_cert) and os.path.exists(self.https_key)):
                logger.warning("Disabled HTTPS because of missing CERT and KEY files")
                settings.ENABLE_HTTPS = self.enable_https = False

    @staticmethod
    def _resolve_path(configured):
        if not configured:
            return None
        path = os.path.realpath(configured)
        if not os.path.exists(path) and not os.path.isabs(configured):
            path = os.path.realpath(os.path.join(settings.DATA_DIR, configured))
        return path

    def _listen_host(self) -> str:
        host = self.options["host"]
        if host == "":
            return "::"
        return host

    def _bind(self) -> socket.socket:
        host = self.options["host"]
        port = int(self.options["port"])
        if host == "" or ":" in host:
            family = socket.AF_INET6
            address = (host.strip("[]") or "::", port)
        else:
            family = socket.AF_INET
            address = (host, port)
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            if host == "":
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(address)
            sock.listen(128)
            sock.set_inheritable(True)
        except Exception:
            sock.close()
            raise
        self.options["port"] = sock.getsockname()[1]
        return sock

    def _build_app(self):
        from frontend.app import create_app

        app = create_app()
        if settings.WEB_USE_GZIP:
            app.wsgi_app = GzipMiddleware(app.wsgi_app)
        if settings.HANDLE_REVERSE_PROXY:
            app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
        return app

    def _defer_tls_handshake(self, server, context) -> None:
        """Werkzeug 3.1 wraps the listening socket, so handshake on the worker."""
        server.ssl_context = context
        original = server.process_request_thread

        def process_request_thread(request, client_address):
            wrapped = None
            try:
                request.settimeout(_HANDSHAKE_TIMEOUT)
                wrapped = context.wrap_socket(request, server_side=True)
                wrapped.settimeout(_REQUEST_TIMEOUT)
            except Exception:
                logger.debug("TLS handshake failed", exc_info=True)
                try:
                    (wrapped or request).close()
                except Exception:
                    pass
                return
            return original(wrapped, client_address)

        server.process_request_thread = process_request_thread

    def _fail_start(self, ex: BaseException) -> None:
        err_msg = ""
        if isinstance(ex, socket_error) and ex.errno == errno.EADDRINUSE:
            if settings.LAUNCH_BROWSER and not self.daemon:
                sickchill.start.launchBrowser("https" if settings.ENABLE_HTTPS else "http", self.options["port"], settings.WEB_ROOT)
                logger.info("Launching browser and exiting")
            err_msg = "already in use!"
        logger.info(f"Could not start webserver on port {self.options['port']}: {err_msg or ex}")
        # noinspection PyProtectedMember
        os._exit(1)

    def run(self):
        if not self.alive:
            return

        protocol = "https" if self.enable_https else "http"
        logger.info(f"Starting SickChill on {protocol}://{self.options['host']}:{self.options['port']}/")
        try:
            sock = self._bind()
        except socket_error as ex:
            self._fail_start(ex)
            return
        except Exception as ex:
            self._fail_start(ex)
            return

        with self._lock:
            if not self.alive:
                sock.close()
                return

        try:
            from werkzeug.serving import make_server

            app = self._build_app()
            server = make_server(
                self._listen_host(),
                int(self.options["port"]),
                app,
                threaded=True,
                fd=sock.fileno(),
            )
            server.timeout = _HANDSHAKE_TIMEOUT
            if self.enable_https:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(self.https_cert, self.https_key)
                self._defer_tls_handshake(server, context)
            else:
                _limit_request_wait(server)
            sock.close()
        except Exception as ex:
            sock.close()
            self._fail_start(ex)
            return

        with self._lock:
            if not self.alive:
                server.server_close()
                return
            self.server = server
            self._serving = True
        try:
            while self.alive:
                try:
                    server.handle_request()
                except OSError:
                    if not self.alive:
                        break
                    raise
        finally:
            with self._lock:
                self._serving = False
            server.server_close()
            if self.server is server:
                self.server = None

    def shutdown(self):
        """Stop accepting. The serve loop closes the socket when it exits."""
        self.alive = False
