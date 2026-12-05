"""Shows blueprint."""

from flask import Blueprint, abort, render_template

from sickchill import logger
from sickchill.services.ui.episodes import show_detail
from sickchill.services.ui.shows import list_shows


def make_blueprint() -> Blueprint:
    blueprint = Blueprint("shows", __name__, template_folder="templates", url_prefix="/shows")

    @blueprint.route("/")
    def shows():
        rows = list_shows()
        logger.info(f"Loading shows page ({len(rows)} shows)")
        return render_template("shows.html", shows=rows)

    @blueprint.route("/<int:indexerid>/")
    def show_page(indexerid: int):
        detail = show_detail(indexerid)
        if detail is None:
            abort(404)
        return render_template("show_detail.html", show=detail)

    return blueprint


blueprint = make_blueprint()
