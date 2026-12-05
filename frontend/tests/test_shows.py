"""Flask test client coverage for the shows list. Does not bind port 8081."""

import base64
import sys
from types import SimpleNamespace

import pytest

from frontend.app import create_app
from sickchill import settings
from sickchill.helper.signed_cookie import create_signed_value, decode_signed_value

# Tornado 6.6.1 create_signed_value(secret="test-secret", name="sickchill_user", value="abc", clock=lambda: 1700000000)
TORNADO_V2_COOKIE = "2|1:0|10:1700000000|14:sickchill_user|4:YWJj|ce88128b7c08856fb0489ba2188390b4d974d8883a44c8a3c337b134b43a0df7"
SECRET = "test-secret"


def _show(name, indexer_id, start_year, imdb_id, paused, status, network):
    return SimpleNamespace(
        name=name,
        indexerid=indexer_id,
        startyear=start_year,
        imdb_id=imdb_id,
        paused=paused,
        status=status,
        network=network,
    )


FIXTURE_SHOWS = [
    _show("<script>", 101, 2024, "tt0000001", 0, "Continuing", "PBS"),
    _show("Second & Show", 202, 1999, "tt0000002", 1, "Ended", "BBC"),
]


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(settings, "WEB_USERNAME", None)
    monkeypatch.setattr(settings, "WEB_PASSWORD", None)
    monkeypatch.setattr(settings, "WEB_COOKIE_SECRET", SECRET)
    monkeypatch.setattr(settings, "WEB_ROOT", "")
    monkeypatch.setattr(settings, "THEME_NAME", "dark")
    monkeypatch.setattr(settings, "GUI_LANG", "en")
    monkeypatch.setattr(settings, "ANON_REDIRECT", "https://anon.example/?")
    monkeypatch.setattr(settings, "CF_AUTH_DOMAIN", "")
    monkeypatch.setattr(settings, "CF_POLICY_AUD", "")
    monkeypatch.setattr(settings, "show_list", list(FIXTURE_SHOWS))
    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def _require_password(monkeypatch):
    monkeypatch.setattr(settings, "WEB_USERNAME", "user")
    monkeypatch.setattr(settings, "WEB_PASSWORD", "secret")


def test_tornado_v2_cookie_fixture_decodes():
    assert decode_signed_value(SECRET, "sickchill_user", TORNADO_V2_COOKIE, clock=lambda: 1700000000) == b"abc"
    assert create_signed_value(SECRET, "sickchill_user", "abc", clock=lambda: 1700000000) == TORNADO_V2_COOKIE.encode()
    with pytest.raises(ValueError, match="cookie secret"):
        create_signed_value("", "sickchill_user", "abc")


def test_show_name_is_escaped_in_html_and_plain_in_json(client):
    page = client.get("/shows/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "&lt;script&gt;" in html
    assert "<script>" not in html
    assert "Second &amp; Show" in html
    assert 'data-frontend="flask"' in html

    payload = client.get("/api/ui/shows")
    assert payload.status_code == 200
    assert payload.is_json
    body = payload.get_json()
    assert body[0]["name"] == "<script>"
    assert body[0]["indexer_id"] == 101
    assert body[1]["name"] == "Second & Show"
    assert body[1]["paused"] is True
    assert body[1]["network"] == "BBC"
    assert "&lt;" not in payload.get_data(as_text=True)


def test_list_contains_fixture_shows_without_loading_mako(client):
    preexisting = {name for name in sys.modules if name == "mako" or name.startswith("mako.")}
    page = client.get("/shows/")
    html = page.get_data(as_text=True)
    assert "Listing Shows" in html
    assert "tt0000001" in html
    assert "tt0000002" in html
    loaded = {name for name in sys.modules if name == "mako" or name.startswith("mako.")}
    assert loaded == preexisting


def test_show_row_drops_zero_indexer_and_year():
    from sickchill.services.ui.shows import show_row

    row = show_row(SimpleNamespace(name="Zero", indexerid=0, startyear=0, imdb_id="", paused=0, status="", network=""))
    assert row["indexer_id"] is None
    assert row["start_year"] is None


def test_local_network_can_read_when_no_password_is_set(client):
    assert client.get("/shows/").status_code == 200
    assert client.get("/api/ui/shows").status_code == 200


def test_password_requires_signed_cookie(client, monkeypatch):
    _require_password(monkeypatch)
    page = client.get("/shows/")
    assert page.status_code == 302
    assert page.headers["Location"].endswith("/login/")
    api = client.get("/api/ui/shows")
    assert api.status_code == 401
    assert api.get_json()["error"] == "unauthorized"

    signed = create_signed_value(SECRET, "sickchill_user", "abc").decode()
    client.set_cookie("sickchill_user", signed)
    assert client.get("/shows/").status_code == 200
    assert client.get("/api/ui/shows").status_code == 200

    client.delete_cookie("sickchill_user")
    client.set_cookie("sickchill_user", "not-a-signed-cookie")
    assert client.get("/shows/").status_code == 302
    assert client.get("/api/ui/shows").status_code == 401


def test_basic_auth_matches_the_configured_password(client, monkeypatch):
    _require_password(monkeypatch)
    response = client.get("/api/ui/shows", headers={"Authorization": "Basic dXNlcjpzZWNyZXQ="})
    assert response.status_code == 200
    denied = client.get("/api/ui/shows", headers={"Authorization": "Basic dXNlcjp3cm9uZw=="})
    assert denied.status_code == 401


def test_basic_auth_accepts_non_ascii_credentials(monkeypatch):
    from sickchill.services.ui.auth import request_is_allowed

    monkeypatch.setattr(settings, "WEB_USERNAME", "é")
    monkeypatch.setattr(settings, "WEB_PASSWORD", "sëcret")
    monkeypatch.setattr(settings, "CF_AUTH_DOMAIN", "")
    monkeypatch.setattr(settings, "CF_POLICY_AUD", "")
    good = base64.b64encode("é:sëcret".encode()).decode()
    wrong = base64.b64encode("é:wrong".encode()).decode()
    assert request_is_allowed(None, f"Basic {good}", "203.0.113.5") is True
    assert request_is_allowed(None, f"Basic {wrong}", "203.0.113.5") is False


def test_cloudflare_decode_allows_only_rs256(monkeypatch):
    from sickchill.helper import helpers
    from sickchill.services.ui import auth

    seen = {}

    def decode(token, key=None, algorithms=None, audience=None):
        seen["token"] = token
        seen["key"] = key
        seen["algorithms"] = algorithms
        seen["audience"] = audience
        return {"email": "viewer@example.com"}

    monkeypatch.setattr(auth, "jwt", SimpleNamespace(decode=decode))
    monkeypatch.setattr(auth, "RSAAlgorithm", SimpleNamespace(from_jwk=lambda key: ("rsa", key)))
    monkeypatch.setattr(settings, "WEB_USERNAME", "user")
    monkeypatch.setattr(settings, "WEB_PASSWORD", "secret")
    monkeypatch.setattr(settings, "CF_AUTH_DOMAIN", "https://team.cloudflareaccess.com")
    monkeypatch.setattr(settings, "CF_POLICY_AUD", "policy-aud")
    calls = []

    def get_url(url, returns=None, timeout=None):
        calls.append((url, returns, timeout))
        return {"keys": [{"kty": "RSA", "alg": "RS256"}]}

    auth._cf_keys["keys"] = None
    auth._cf_keys["at"] = 0.0
    monkeypatch.setattr(helpers, "getURL", get_url)

    assert auth.request_is_allowed(None, None, "203.0.113.5", cf_assertion="header.payload.sig") is True
    assert auth.request_is_allowed(None, None, "203.0.113.5", cf_assertion="header.payload.sig") is True
    assert seen["algorithms"] == ["RS256"]
    assert seen["audience"] == "policy-aud"
    assert seen["key"] == ("rsa", {"kty": "RSA", "alg": "RS256"})
    assert calls == [("https://team.cloudflareaccess.com/cdn-cgi/access/certs", "json", 10)]


def test_cloudflare_failed_lookup_retries_before_the_key_ttl(monkeypatch):
    from sickchill.helper import helpers
    from sickchill.services.ui import auth

    now = {"t": 1000.0}
    monkeypatch.setattr(auth.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(settings, "CF_AUTH_DOMAIN", "https://team.cloudflareaccess.com")
    calls = []

    def get_url(url, returns=None, timeout=None):
        calls.append(now["t"])
        return {}

    auth._cf_keys["keys"] = None
    auth._cf_keys["at"] = 0.0
    monkeypatch.setattr(helpers, "getURL", get_url)
    try:
        assert auth._cloudflare_keys() == []
        now["t"] = 1029.0
        assert auth._cloudflare_keys() == []
        assert calls == [1000.0]
        now["t"] = 1030.0
        assert auth._cloudflare_keys() == []
        assert calls == [1000.0, 1030.0]

        calls.clear()
        auth._cf_keys["keys"] = None

        def get_keys(url, returns=None, timeout=None):
            calls.append(now["t"])
            return {"keys": [{"kty": "RSA"}]}

        monkeypatch.setattr(helpers, "getURL", get_keys)
        assert auth._cloudflare_keys() == [{"kty": "RSA"}]
        now["t"] = 1629.0
        assert auth._cloudflare_keys() == [{"kty": "RSA"}]
        assert calls == [1030.0]
        now["t"] = 1630.0
        assert auth._cloudflare_keys() == [{"kty": "RSA"}]
        assert calls == [1030.0, 1630.0]
    finally:
        auth._cf_keys["keys"] = None
        auth._cf_keys["at"] = 0.0
