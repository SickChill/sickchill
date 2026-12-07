"""Legacy URLs served by the Flask app. Does not bind port 8081."""

from __future__ import annotations

import os

import pytest

from frontend.app import create_app
from sickchill import settings
from sickchill.show.image_cache import ImageCache

API_KEY = "legacy-test-key"
SECRET = "test-secret"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "WEB_USERNAME", None)
    monkeypatch.setattr(settings, "WEB_PASSWORD", None)
    monkeypatch.setattr(settings, "WEB_COOKIE_SECRET", SECRET)
    monkeypatch.setattr(settings, "WEB_ROOT", "")
    monkeypatch.setattr(settings, "API_KEY", API_KEY)
    monkeypatch.setattr(settings, "THEME_NAME", "dark")
    monkeypatch.setattr(settings, "GUI_LANG", "en")
    monkeypatch.setattr(settings, "ANON_REDIRECT", "")
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "DEVELOPER", False)
    monkeypatch.setattr(settings, "show_list", [])
    monkeypatch.setattr(settings, "IMAGE_CACHE", ImageCache())
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def test_legacy_shows_command_succeeds(client):
    response = client.get(f"/api/{API_KEY}/?cmd=shows")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["result"] == "success"


def test_bad_api_key_is_rejected(client):
    response = client.get("/api/not-the-key/?cmd=shows")
    assert response.status_code == 404
    assert "Wrong API key used" in response.get_data(as_text=True)


def test_empty_api_key_does_not_match_every_api_path(client, monkeypatch):
    monkeypatch.setattr(settings, "API_KEY", "")
    uix = client.get("/api/uix?cmd=sb.ping")
    assert uix.status_code == 404
    assert "Wrong API key used" in uix.get_data(as_text=True)
    builder = client.get("/api/builderfoo?cmd=sb.ping")
    assert builder.status_code == 404
    assert "Wrong API key used" in builder.get_data(as_text=True)
    ui = client.get("/api/ui/shows")
    assert ui.status_code == 200


def test_show_poster_returns_image_bytes(client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "IMAGE_CACHE", ImageCache())
    poster = settings.IMAGE_CACHE.poster_path(4242)
    os.makedirs(os.path.dirname(poster), exist_ok=True)
    payload = b"\xff\xd8\xff\xd9"
    with open(poster, "wb") as handle:
        handle.write(payload)

    response = client.get(f"/api/{API_KEY}/?cmd=show.getposter&indexerid=4242")
    assert response.status_code == 200
    assert response.mimetype == "image/jpeg"
    assert response.data == payload


def test_login_page_and_cookie(client, monkeypatch):
    monkeypatch.setattr(settings, "WEB_USERNAME", "user")
    monkeypatch.setattr(settings, "WEB_PASSWORD", "secret")
    page = client.get("/login/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "username" in html.lower()
    assert "mako error" not in html.lower()

    posted = client.post("/login/", data={"username": "user", "password": "secret", "remember_me": "1"})
    assert posted.status_code in {301, 302}
    assert "sickchill_user" in posted.headers.get("Set-Cookie", "")


def test_missing_static_file_is_404(client):
    response = client.get("/css/no-such-sickchill-file.css")
    assert response.status_code == 404


def test_known_static_css_is_served(client):
    response = client.get("/css/style.css")
    assert response.status_code == 200
    assert "text/css" in (response.mimetype or "")
    assert "max-age=31536000" not in response.headers.get("Cache-Control", "")

    versioned = client.get("/css/style.css?v=abc")
    assert versioned.status_code == 200
    assert versioned.headers.get("Cache-Control") == "public, max-age=31536000"

    missing = client.get("/css/no-such-sickchill-file.css?v=abc")
    assert missing.status_code == 404


def test_routes_compile_once(client, monkeypatch):
    from sickchill.views import dispatch

    dispatch._route_cache["key"] = None
    dispatch._route_cache["routes"] = None
    calls = []
    real_compile = dispatch.re.compile

    def counting(pattern, flags=0):
        calls.append(pattern)
        return real_compile(pattern, flags)

    monkeypatch.setattr(dispatch.re, "compile", counting)
    known = client.get("/login/")
    assert known.status_code in {200, 302}
    routes = dispatch._route_cache["routes"]
    assert routes
    route_patterns = {pattern if str(pattern).endswith("$") else pattern + "$" for pattern, _regex, _handler, _name in routes}
    assert route_patterns.issubset(set(calls))
    after_known = len(calls)

    # The index route matches every other path and redirects an unknown page home.
    missing = client.get("/this-page-is-not-a-sickchill-route")
    assert missing.status_code == 302
    assert missing.headers.get("Location", "").endswith("/home/")
    assert dispatch._route_cache["routes"] is routes
    assert route_patterns.isdisjoint(calls[after_known:])

    home = dispatch.reverse_url("home", "")
    assert home.startswith("/home")
    assert dispatch._route_cache["routes"] is routes
    assert route_patterns.isdisjoint(calls[after_known:])
