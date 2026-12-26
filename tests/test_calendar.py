"""Calendar iCal feed uses one joined episode query."""

from datetime import timedelta
from types import SimpleNamespace

from sickchill.common import WANTED
from sickchill.helper.network_timezones import sc_today
from sickchill.tv import TVShow
from sickchill.views.calendar import CalendarHandler
from tests import conftest


def _save_show(indexer_id, name, status="Continuing", paused=False):
    show = TVShow(1, indexer_id, "en")
    show.name = name
    show.status = status
    show.paused = paused
    show.network = "HBO"
    show.airs = "Sunday 9:00 PM"
    show.runtime = 60
    show.save_to_db()
    return show


def _save_episode(show, season, episode, name, airdate, description=""):
    episode_object = show.get_episode(season, episode)
    episode_object.name = name
    episode_object.status = WANTED
    episode_object.airdate = airdate
    episode_object.description = description
    episode_object.save_to_db()
    return episode_object


class CalendarJoinedQueryTests(conftest.SickChillTestDBCase):
    def _handler(self):
        handler = CalendarHandler.__new__(CalendarHandler)
        handler.request = SimpleNamespace(remote_ip="127.0.0.1")
        handler.get_argument = lambda name, default=None: default
        return handler

    def test_calendar_includes_continuing_unpaused_episodes_in_range(self):
        today = sc_today()
        active = _save_show(9201, "Active Show")
        paused = _save_show(9202, "Paused Show", paused=True)
        ended = _save_show(9203, "Ended Show", status="Ended")
        _save_episode(active, 1, 1, "Pilot", today, "First episode")
        _save_episode(active, 1, 2, "Too Far", today + timedelta(weeks=60))
        _save_episode(paused, 1, 1, "Paused Pilot", today)
        _save_episode(ended, 1, 1, "Ended Pilot", today)

        ical = self._handler().calendar()

        self.assertIn("BEGIN:VCALENDAR", ical)
        self.assertIn("SUMMARY: Active Show - 1x1 - Pilot", ical)
        self.assertIn("First episode", ical)
        self.assertNotIn("Too Far", ical)
        self.assertNotIn("Paused Show", ical)
        self.assertNotIn("Ended Show", ical)
        self.assertTrue(ical.endswith("END:VCALENDAR"))
