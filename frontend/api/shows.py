"""``/api/ui/shows`` routes."""

from flask import Blueprint, jsonify, request

from sickchill.services.ui.episodes import StatusUpdateError, set_episode_status, show_detail
from sickchill.services.ui.shows import list_shows


def _status_value(value):
    """An integer status code. Booleans and fractional numbers are rejected."""
    if isinstance(value, (bool, float)):
        raise ValueError
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    raise ValueError


def make_blueprint() -> Blueprint:
    blueprint = Blueprint("ui_api", __name__, url_prefix="/api/ui")

    @blueprint.get("/shows")
    def shows_json():
        return jsonify(list_shows())

    @blueprint.get("/shows/<int:indexerid>")
    def show_json(indexerid: int):
        detail = show_detail(indexerid)
        if detail is None:
            return jsonify(error="Show not in show list"), 404
        return jsonify(detail)

    @blueprint.get("/shows/<int:indexerid>/episodes")
    def episodes_json(indexerid: int):
        detail = show_detail(indexerid)
        if detail is None:
            return jsonify(error="Show not in show list"), 404
        return jsonify(detail["episodes"])

    @blueprint.post("/shows/<int:indexerid>/episodes/status")
    def episode_status(indexerid: int):
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="Invalid status"), 400
        try:
            status = _status_value(payload.get("status"))
        except (TypeError, ValueError):
            return jsonify(error="Invalid status"), 400
        episodes = payload.get("episodes") or []
        if not isinstance(episodes, list):
            return jsonify(error="No episodes"), 400
        try:
            return jsonify(set_episode_status(indexerid, [str(item) for item in episodes], status))
        except StatusUpdateError as error:
            return jsonify(error=str(error)), error.status_code

    return blueprint
