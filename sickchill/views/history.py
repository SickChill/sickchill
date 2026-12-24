import sickchill.start
from sickchill import logger, settings
from sickchill.helper import try_int, ui
from sickchill.show.History import History as HistoryTool
from sickchill.views.common import PageTemplate
from sickchill.views.index import WebRoot
from sickchill.views.routes import Route


def _history_item(dates, show_id, season, episode):
    return {"dates": str(dates).split("$"), "show_id": show_id, "season": season, "episode": episode}


def _posted_history_items(get_arguments):
    """Read the history rows selected for removal.

    The history page posts each selected row as a nested array, which jQuery
    encodes as ``items[0][]``, ``items[1][]``, and so on. Older posts used a
    comma-separated ``items`` or ``items[]`` value.
    """
    items = []
    for raw in list(get_arguments("items")) + list(get_arguments("items[]")):
        parts = raw.split(",")
        if len(parts) >= 4:
            items.append(_history_item(parts[0], parts[1], parts[2], parts[3]))
    if items:
        return items

    index = 0
    while True:
        values = list(get_arguments(f"items[{index}][]")) or list(get_arguments(f"items[{index}]"))
        if not values:
            break
        if len(values) == 1:
            values = values[0].split(",")
        if len(values) >= 4:
            items.append(_history_item(values[0], values[1], values[2], values[3]))
        index += 1
    return items


@Route("/history(/?.*)", name="history")
class History(WebRoot):
    def initialize(self):
        super().initialize()
        self.history = HistoryTool()

    def index(self):
        settings.HISTORY_LIMIT = try_int(self.get_query_argument("limit", default="100"), 100)
        sickchill.start.save_config()

        compact = []
        data = self.history.get(settings.HISTORY_LIMIT)

        for row in data:
            action = {"action": row["action"], "provider": row["provider"], "resource": row["resource"], "time": row["date"]}

            if not any(
                (
                    history["show_id"] == row["show_id"]
                    and history["season"] == row["season"]
                    and history["episode"] == row["episode"]
                    and history["quality"] == row["quality"]
                )
                for history in compact
            ):
                history = {
                    "actions": [action],
                    "episode": row["episode"],
                    "quality": row["quality"],
                    "resource": row["resource"],
                    "season": row["season"],
                    "show_id": row["show_id"],
                    "show_name": row["show_name"],
                    "provider": row["provider"],
                }

                compact.append(history)
            else:
                index = next(
                    i
                    for i, item in enumerate(compact)
                    if item["show_id"] == row["show_id"]
                    and item["season"] == row["season"]
                    and item["episode"] == row["episode"]
                    and item["quality"] == row["quality"]
                )
                history = compact[index]
                history["actions"].append(action)
                history["actions"].sort(key=lambda x: x["time"], reverse=True)

        t = PageTemplate(rh=self, filename="history.html")
        submenu = [
            {"title": _("Remove Selected"), "path": "history/removeHistory", "icon": "fa fa-eraser", "class": "removehistory", "confirm": False},
            {"title": _("Clear History"), "path": "history/clearHistory", "icon": "fa fa-trash", "class": "clearhistory", "confirm": True},
            {"title": _("Trim History"), "path": "history/trimHistory", "icon": "fa fa-scissors", "class": "trimhistory", "confirm": True},
        ]

        return t.render(
            historyResults=data,
            compactResults=compact,
            limit=settings.HISTORY_LIMIT,
            submenu=submenu,
            title=_("History"),
            header=_("History"),
            topmenu="history",
            controller="history",
            action="index",
        )

    def removeHistory(self):
        log_items = _posted_history_items(self.get_body_arguments)
        if log_items:
            try:
                removed = self.history.remove(log_items)
            except Exception as error:
                logger.error(f"Unable to remove selected history entries: {error}")
                removed = False

            if removed:
                ui.notifications.message(_("Selected history entries removed"))
            else:
                ui.notifications.error(_("Unable to remove selected history entries"))

        return self.redirect("/history/")

    def clearHistory(self):
        self.history.clear()

        ui.notifications.message(_("History cleared"))

        return self.redirect("/history/")

    def trimHistory(self):
        self.history.trim()

        ui.notifications.message(_("Removed history entries older than 30 days"))

        return self.redirect("/history/")
