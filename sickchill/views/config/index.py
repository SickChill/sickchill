import json
import os

from sickchill import logger
from sickchill.init_helpers import get_current_version, get_git_revision
from sickchill.views.common import PageTemplate
from sickchill.views.http import addslash
from sickchill.views.index import WebRoot
from sickchill.views.routes import Route


@Route("/config(/?.*)", name="config:main")
class Config(WebRoot):
    @staticmethod
    def ConfigMenu():
        menu = [
            {"title": _("General"), "path": "config/general/", "icon": "fa fa-cog"},
            {"title": _("Backup/Restore"), "path": "config/backuprestore/", "icon": "fa fa-floppy-o"},
            {"title": _("Search Settings"), "path": "config/search/", "icon": "fa fa-search"},
            {"title": _("Search Providers"), "path": "config/providers/", "icon": "fa fa-plug"},
            {"title": _("Subtitles Settings"), "path": "config/subtitles/", "icon": "fa fa-language"},
            {"title": _("Post Processing"), "path": "config/postProcessing/", "icon": "fa fa-refresh"},
            {"title": _("Notifications"), "path": "config/notifications/", "icon": "fa fa-bell-o"},
            {"title": _("Anime"), "path": "config/anime/", "icon": "fa fa-eye"},
        ]

        return menu

    @staticmethod
    def log_configuration_save(page: str) -> None:
        """Emit a single debug line identifying which config page is being saved."""
        logger.debug(f"Saving configuration: {page}")

    def config_save_response(self, redirect_path: str):
        """Return JSON for AJAX config saves so the page can stay put; otherwise redirect."""
        requested_with = self.request.headers.get("X-Requested-With", "")
        if requested_with.lower() == "xmlhttprequest":
            self.set_header("Content-Type", "application/json")
            self.set_header("Cache-Control", "max-age=0,no-cache,no-store")
            return json.dumps({"result": "success"})
        return self.redirect(redirect_path)

    @addslash
    def index(self):
        t = PageTemplate(rh=self, filename="config.html")
        try:
            import getpass

            sc_user = getpass.getuser()
        except Exception:
            sc_user = os.getuid()

        try:
            import locale

            sc_locale = locale.getdefaultlocale()
        except Exception:
            sc_locale = "Unknown", "Unknown"

        try:
            import ssl

            ssl_version = ssl.OPENSSL_VERSION
        except Exception:
            ssl_version = "Unknown"

        sc_branch, sc_revision = get_git_revision()
        return t.render(
            submenu=self.ConfigMenu(),
            title=_("SickChill Configuration"),
            header=_("SickChill Configuration"),
            topmenu="config",
            sc_user=sc_user,
            sc_locale=sc_locale,
            ssl_version=ssl_version,
            sc_version=get_current_version(),
            sc_branch=sc_branch,
            sc_revision=sc_revision,
        )
