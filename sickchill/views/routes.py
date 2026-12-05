from typing import ClassVar


class Route(object):
    routes: ClassVar[list] = []

    def __init__(self, uri, name=None):
        self._uri = uri
        self.name = name

    def __call__(self, handler):
        """Gets called when we decorate a class"""
        name = self.name or handler.__name__
        self.routes.append((self._uri, handler, name))
        return handler

    @classmethod
    def get_routes(cls, web_root=""):
        """Return a reversed copy. Does not reverse ``cls.routes`` in place."""
        return [(web_root + _uri, handler, name) for _uri, handler, name in reversed(cls.routes)]


def route_redirect(src, dst, name=None):
    """Kept for callers that used to append a Tornado redirect. Unused."""
    del src, dst, name
