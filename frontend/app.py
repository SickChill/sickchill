"""
Flask application for the SickChill web UI.

``create_app`` builds the app for the test client and for ``SCWebServer``.
Importing this module does not listen.
"""

import builtins
from logging.config import dictConfig

from flask import Flask, g, jsonify, redirect, request

from frontend.api import make_blueprint as make_api_blueprint
from frontend.shows.views import make_blueprint as make_shows_blueprint
from sickchill import settings
from sickchill.helper import helpers
from sickchill.services.ui.auth import request_is_allowed


def _translate(message: str) -> str:
    fn = getattr(builtins, "_", None)
    if callable(fn):
        return fn(message)
    return message


def _theme_name() -> str:
    if settings.THEME_NAME in {"dark", "light"}:
        return settings.THEME_NAME
    return "dark"


def inject_ui() -> dict:
    theme = _theme_name()
    colors = {"dark": "#15528F", "light": "#333333"}
    return {
        "web_root": settings.WEB_ROOT or "",
        "theme_name": theme,
        "theme_color": colors[theme],
        "current_user": bool(getattr(g, "current_user", False)),
        "anon_redirect": helpers.anon_url,
        "gui_lang": settings.GUI_LANG or "en",
        "_": _translate,
    }


def _ui_path() -> str:
    path = request.path or "/"
    root = settings.WEB_ROOT or ""
    if root and root != "/" and path.startswith(root):
        path = path[len(root) :] or "/"
    return path


def require_user():
    """Gate only the new ``/shows`` and ``/api/ui`` pages.

    Legacy handlers apply their own login check. ``/api/<key>`` checks the
    key in the path and must not be redirected to the login form.
    """
    path = _ui_path()
    if path.startswith(("/static/", "/login")):
        return None
    if not (path == "/shows" or path.startswith(("/shows/", "/api/ui/")) or path == "/api/ui"):
        return None
    allowed = request_is_allowed(
        cookie_value=request.cookies.get("sickchill_user"),
        authorization=request.headers.get("Authorization"),
        remote_ip=request.remote_addr,
        cf_cookie=request.cookies.get("CF_Authorization"),
        cf_assertion=request.headers.get("Cf-Access-Jwt-Assertion"),
    )
    g.current_user = allowed
    if allowed:
        return None
    if path.startswith("/api/ui"):
        return jsonify(error="unauthorized"), 401
    return redirect((settings.WEB_ROOT or "") + "/login/")


def _mount(blueprint, suffix: str):
    root = settings.WEB_ROOT or ""
    blueprint.url_prefix = f"{root}{suffix}"
    return blueprint


def create_app(config_object: type | None = None) -> Flask:
    """Build the Flask app. Does not bind a port."""
    app = Flask(__name__, template_folder="templates", static_folder="static", static_url_path="/static")
    app.config.from_object(config_object or BaseConfig)
    app.jinja_options = {**app.jinja_options, "autoescape": True}
    app.context_processor(inject_ui)
    app.before_request(require_user)
    app.register_blueprint(_mount(make_shows_blueprint(), "/shows"))
    app.register_blueprint(_mount(make_api_blueprint(), "/api/ui"))
    from sickchill.views.dispatch import register

    register(app)
    return app


class BaseConfig:
    """
    Base config class
    """

    DEBUG = False
    TESTING = False


class ProductionConfig(BaseConfig):
    """
    Production specific config
    """

    DEBUG = False


class DevelopmentConfig(BaseConfig):
    """
    Development environment specific configuration
    """

    DEBUG = True
    TESTING = True


if __name__ == "__main__":
    dictConfig(
        {
            "version": 1,
            "formatters": {
                "default": {
                    "format": "[%(asctime)s] %(levelname)s in %(module)s: %(message)s",
                }
            },
            "handlers": {"wsgi": {"class": "logging.StreamHandler", "stream": "ext://flask.logging.wsgi_errors_stream", "formatter": "default"}},
            "root": {"level": "DEBUG", "handlers": ["wsgi"]},
        }
    )
