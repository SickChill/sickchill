"""JSON API the new pages call. Mounted at ``/api/ui``."""

from frontend.api.shows import make_blueprint

__all__ = ["make_blueprint"]
