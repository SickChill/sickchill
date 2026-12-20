"""Checks for the views review. Does not bind port 8081."""

from __future__ import annotations

import gzip
import hashlib
import os
import shutil
import socket
import ssl
import subprocess
import time

import pytest

from frontend.app import create_app
from sickchill import settings
from sickchill.views.common import linkify
from sickchill.views.dispatch import reverse_url
from sickchill.views.http import HTTPError, static_version
from sickchill.views.server_settings import GzipMiddleware, SCWebServer
from tests.link_helpers import directory_link


def _client(monkeypatch, web_root=""):
    monkeypatch.setattr(settings, "WEB_USERNAME", None)
    monkeypatch.setattr(settings, "WEB_PASSWORD", None)
    monkeypatch.setattr(settings, "WEB_COOKIE_SECRET", "test-secret")
    monkeypatch.setattr(settings, "WEB_ROOT", web_root)
    monkeypatch.setattr(settings, "API_KEY", "legacy-test-key")
    monkeypatch.setattr(settings, "THEME_NAME", "dark")
    monkeypatch.setattr(settings, "GUI_LANG", "en")
    monkeypatch.setattr(settings, "ANON_REDIRECT", "")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "DEVELOPER", False)
    monkeypatch.setattr(settings, "show_list", [])
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def test_linkify_escapes_text_outside_the_url():
    result = linkify("<img src=x onerror=alert(1)> https://example.org/a?b=1&c=2")
    assert "<img" not in result
    assert "&lt;img src=x onerror=alert(1)&gt; " in result
    anchor = '<a href="https://example.org/a?b=1&amp;c=2">https://example.org/a?b=1&amp;c=2</a>'
    assert result.endswith(anchor)
    assert linkify("a<b") == "a&lt;b"
    assert linkify("See https://example.org/path.") == 'See <a href="https://example.org/path">https://example.org/path</a>.'


def test_plus_in_web_root_matches_and_stays_literal_in_urls(monkeypatch):
    client = _client(monkeypatch, "/sick+chill")
    monkeypatch.setattr(settings, "WEB_USERNAME", "user")
    monkeypatch.setattr(settings, "WEB_PASSWORD", "secret")
    response = client.get("/sick+chill/login/")
    assert response.status_code == 200
    assert reverse_url("movies-add", "add") == "/sick+chill/movies/add/"


def test_static_version_reads_cache_images_from_cache_dir(tmp_path, monkeypatch):
    artwork = tmp_path / "artwork" / "images"
    artwork.mkdir(parents=True)
    (artwork / "poster.jpg").write_bytes(b"poster-bytes")
    nested = artwork / "trakt_trending"
    nested.mkdir()
    (nested / "42.jpg").write_bytes(b"trakt-bytes")
    decoy = tmp_path / "cache" / "images"
    decoy.mkdir(parents=True)
    (decoy / "poster.jpg").write_bytes(b"wrong-bytes")
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "artwork"))

    assert static_version("cache/images/poster.jpg") == hashlib.sha512(b"poster-bytes").hexdigest()
    assert static_version("cache/images/trakt_trending/42.jpg") == hashlib.sha512(b"trakt-bytes").hexdigest()


def test_static_version_keeps_gui_assets_under_gui(tmp_path, monkeypatch):
    css = tmp_path / "gui" / "slick" / "css"
    css.mkdir(parents=True)
    (css / "style.css").write_bytes(b"body{}")
    monkeypatch.setattr(settings, "PROG_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "GUI_NAME", "slick")
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "artwork"))

    assert static_version("css/style.css") == hashlib.sha512(b"body{}").hexdigest()
    style = css / "style.css"
    style.write_bytes(b"div{}")
    stamped = style.stat()
    os.utime(style, ns=(stamped.st_atime_ns, stamped.st_mtime_ns + 1_000_000))
    assert static_version("css/style.css") == hashlib.sha512(b"div{}").hexdigest()


def test_static_files_stay_inside_their_root(tmp_path, monkeypatch):
    css = tmp_path / "gui" / "slick" / "css"
    css.mkdir(parents=True)
    (css / "style.css").write_bytes(b"body{}")
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"secret")
    leak_path = "css/leak.txt"
    leak_url = "/css/leak.txt"
    try:
        (css / "leak.txt").symlink_to(secret)
    except OSError:
        if os.name != "nt":
            raise
        # A file symlink needs a privilege this account may not have. A junction still
        # lets realpath walk out of the static root, which is the check under test.
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"secret")
        directory_link(css / "leak", outside)
        leak_path = "css/leak/secret.txt"
        leak_url = "/css/leak/secret.txt"
    monkeypatch.setattr(settings, "PROG_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "GUI_NAME", "slick")
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path / "missing-cache"))

    with pytest.raises(HTTPError) as escaped:
        static_version("css/../../secret.txt")
    assert escaped.value.status_code == 403
    with pytest.raises(HTTPError) as linked:
        static_version(leak_path)
    assert linked.value.status_code == 403

    client = _client(monkeypatch)
    served = client.get("/css/style.css")
    assert served.status_code == 200
    assert served.data == b"body{}"
    blocked = client.get(leak_url)
    assert blocked.status_code == 403
    assert b"secret" not in blocked.data
    parent = client.get("/css/../secret.txt")
    assert parent.status_code != 200
    assert b"secret" not in parent.data


def test_route_capture_is_not_unquoted_twice(monkeypatch):
    from sickchill.views.movies import MoviesHandler

    seen = {}

    def details(self):
        seen["slug"] = self.path_kwargs.get("slug")
        return "ok"

    monkeypatch.setattr(MoviesHandler, "details", details)
    client = _client(monkeypatch)
    encoded = client.get("/movies/details/foo%2520bar/")
    assert encoded.status_code == 200
    assert seen["slug"] == "foo%20bar"

    ordinary = client.get("/movies/details/foo%20bar/")
    assert ordinary.status_code == 200
    assert seen["slug"] == "foo bar"


class _Closing:
    def __init__(self, chunks, fail=False):
        self.chunks = chunks
        self.fail = fail
        self.closed = False

    def __iter__(self):
        if self.fail:
            raise RuntimeError("iteration failed")
        yield from self.chunks

    def close(self):
        self.closed = True


def _gzip(app, accept):
    started = {}

    def start_response(status, headers, exc_info=None):
        started["status"] = status
        started["headers"] = list(headers)

    body = b"".join(GzipMiddleware(app)({"HTTP_ACCEPT_ENCODING": accept}, start_response))
    return body, started["headers"]


def _text_app(headers, body=b"<p>ok</p>", iterable=None):
    def app(environ, start_response):
        start_response("200 OK", headers)
        return iterable if iterable is not None else [body]

    return app


def _header_map(headers):
    mapped = {}
    for key, value in headers:
        mapped.setdefault(key.lower(), []).append(value)
    return mapped


def test_gzip_closes_the_iterable_when_iteration_fails():
    iterable = _Closing([b"x"], fail=True)
    app = _text_app([("Content-Type", "text/html")], iterable=iterable)
    with pytest.raises(RuntimeError, match="iteration failed"):
        _gzip(app, "gzip")
    assert iterable.closed


def test_gzip_q_zero_is_uncompressed_and_still_varies():
    iterable = _Closing([b"<p>ok</p>"])
    app = _text_app([("Content-Type", "text/html"), ("Vary", "Accept-Language")], iterable=iterable)
    body, headers = _gzip(app, "identity;q=1, gzip;q=0")
    mapped = _header_map(headers)
    assert body == b"<p>ok</p>"
    assert "content-encoding" not in mapped
    assert mapped["vary"] == ["Accept-Language, Accept-Encoding"]
    assert iterable.closed is False


def test_gzip_q_one_compresses_and_merges_vary():
    app = _text_app([("Content-Type", "text/html; charset=utf-8"), ("Content-Length", "8"), ("Vary", "Accept-Language")])
    body, headers = _gzip(app, "gzip;q=1")
    mapped = _header_map(headers)
    assert gzip.decompress(body) == b"<p>ok</p>"
    assert mapped["content-encoding"] == ["gzip"]
    assert mapped["vary"] == ["Accept-Language, Accept-Encoding"]
    assert mapped["content-length"] == [str(len(body))]


def test_gzip_star_is_accepted_and_existing_vary_is_kept():
    app = _text_app([("Content-Type", "application/json"), ("Vary", "*")])
    body, headers = _gzip(app, "*")
    mapped = _header_map(headers)
    assert gzip.decompress(body) == b"<p>ok</p>"
    assert mapped["vary"] == ["*"]

    app = _text_app([("Content-Type", "text/plain"), ("Vary", "accept-encoding")])
    _body, headers = _gzip(app, "gzip")
    assert _header_map(headers)["vary"] == ["accept-encoding"]


def test_gzip_does_not_vary_images_or_match_a_lookalike_token():
    app = _text_app([("Content-Type", "image/jpeg")], body=b"\xff\xd8")
    body, headers = _gzip(app, "gzip")
    assert body == b"\xff\xd8"
    assert "vary" not in _header_map(headers)
    assert "content-encoding" not in _header_map(headers)

    body, headers = _gzip(app, "notgzip")
    assert body == b"\xff\xd8"
    assert "content-encoding" not in _header_map(headers)

    image = _Closing([b"\xff\xd8"])
    app = _text_app([("Content-Type", "image/jpeg")], iterable=image)
    body, headers = _gzip(app, "gzip")
    assert body == b"\xff\xd8"
    assert image.closed is False
    assert "vary" not in _header_map(headers)


def _server(monkeypatch, **options):
    monkeypatch.setattr(settings, "API_KEY", "view-review-key")
    monkeypatch.setattr(settings, "WEB_ROOT", "")
    monkeypatch.setattr(settings, "ENABLE_HTTPS", False)
    options.setdefault("enable_https", False)
    options.setdefault("port", 0)
    options.setdefault("host", "127.0.0.1")
    return SCWebServer(options)


def test_plain_request_thread_sets_the_idle_timeout():
    from sickchill.views.server_settings import _REQUEST_TIMEOUT, _limit_request_wait

    class Sock:
        def __init__(self):
            self.timeout = None

        def settimeout(self, value):
            self.timeout = value

    class Server:
        def process_request_thread(self, request, client_address):
            assert request.timeout == _REQUEST_TIMEOUT

    server = Server()
    _limit_request_wait(server)
    server.process_request_thread(Sock(), ("127.0.0.1", 1))


def test_tls_handshake_sets_the_request_timeout():
    from sickchill.views.server_settings import _REQUEST_TIMEOUT

    class Sock:
        def __init__(self):
            self.timeouts = []

        def settimeout(self, value):
            self.timeouts.append(value)

    wrapped = Sock()

    class Context:
        def wrap_socket(self, request, server_side=False):
            assert server_side is True
            assert request.timeouts == [0.5]
            return wrapped

    class Server:
        def process_request_thread(self, request, client_address):
            assert request is wrapped

    request = Sock()
    server = Server()
    SCWebServer._defer_tls_handshake(None, server, Context())
    server.process_request_thread(request, ("127.0.0.1", 1))
    assert wrapped.timeouts == [_REQUEST_TIMEOUT]


def test_ipv4_host_binds_inet(monkeypatch):
    server = _server(monkeypatch, host="127.0.0.1")
    sock = server._bind()
    try:
        assert sock.family == socket.AF_INET
        assert sock.getsockname()[0] == "127.0.0.1"
    finally:
        sock.close()


def test_explicit_ipv6_host_binds_inet6(monkeypatch):
    if not socket.has_ipv6:
        pytest.skip("IPv6 is unavailable")
    server = _server(monkeypatch, host="[::1]")
    try:
        sock = server._bind()
    except OSError as error:
        pytest.skip(f"IPv6 bind is unavailable: {error}")
    else:
        try:
            assert sock.family == socket.AF_INET6
            assert sock.getsockname()[0] == "::1"
        finally:
            sock.close()


def test_empty_host_binds_dual_stack_ipv6(monkeypatch):
    if not socket.has_ipv6:
        pytest.skip("IPv6 is unavailable")
    server = _server(monkeypatch, host="")
    try:
        sock = server._bind()
    except OSError as error:
        pytest.skip(f"IPv6 bind is unavailable: {error}")
    else:
        try:
            assert sock.family == socket.AF_INET6
            assert sock.getsockname()[0] == "::"
            assert sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 0
        finally:
            sock.close()


def test_stalled_tls_client_does_not_block_the_server(tmp_path, monkeypatch):
    if shutil.which("openssl") is None:
        pytest.skip("openssl is unavailable")
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    result = subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:prime256v1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=localhost",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(result.stderr)
    monkeypatch.setattr(settings, "HTTPS_CERT", str(cert))
    monkeypatch.setattr(settings, "HTTPS_KEY", str(key))
    monkeypatch.setattr(settings, "ENABLE_HTTPS", True)
    server = _server(monkeypatch, host="127.0.0.1", port=0, enable_https=True)
    server.start()
    stalled = None
    try:
        deadline = time.monotonic() + 15
        while not server._serving and time.monotonic() < deadline:
            if not server.is_alive():
                pytest.fail("web server exited before it started listening")
            time.sleep(0.05)
        assert server._serving
        port = int(server.options["port"])
        assert port != 8081
        stalled = socket.create_connection(("127.0.0.1", port), timeout=2)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection(("127.0.0.1", port), timeout=2)
        try:
            tls = context.wrap_socket(raw, server_hostname="localhost")
            tls.settimeout(5)
            tls.sendall(b"GET /login/ HTTP/1.0\r\nHost: localhost\r\n\r\n")
            data = b""
            while not data.startswith(b"HTTP/"):
                chunk = tls.recv(4096)
                if not chunk:
                    break
                data += chunk
            assert data.startswith(b"HTTP/")
        finally:
            raw.close()
        server.shutdown()
        server.join(5)
        assert not server.is_alive()
    finally:
        if stalled is not None:
            stalled.close()
        server.shutdown()
        server.join(5)
