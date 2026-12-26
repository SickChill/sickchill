import datetime

from sickchill import db, logger, settings
from sickchill.helper import network_timezones, try_int
from sickchill.helper.network_timezones import sc_today
from sickchill.views.http import authenticated
from sickchill.views.index import BaseHandler


class CalendarHandler(BaseHandler):
    def get(self):
        if settings.CALENDAR_UNPROTECTED:
            self.write(self.calendar())
        else:
            self.calendar_auth()

    @authenticated
    def calendar_auth(self):
        self.write(self.calendar())

    # Raw iCalendar implementation by Pedro Jose Pereira Vieito (@pvieito).
    #
    # iCalendar (iCal) - Standard RFC 5545 <http://tools.ietf.org/html/rfc5546>
    # Works with iCloud, Google Calendar and Outlook.
    def calendar(self):
        """Provides a subscribeable URL for iCal subscriptions"""

        logger.info(f"Receiving iCal request from {self.request.remote_ip}")

        # Create a iCal string
        ical_parts = [
            "BEGIN:VCALENDAR\r\n",
            "VERSION:2.0\r\n",
            "X-WR-CALNAME:SickChill\r\n",
            "X-WR-CALDESC:SickChill\r\n",
            "PRODID://SickChill Upcoming Episodes//\r\n",
        ]

        future_weeks = try_int(self.get_argument("future", "52"), 52)
        past_weeks = try_int(self.get_argument("past", "52"), 52)

        # Limit dates
        past_date = (sc_today() + datetime.timedelta(weeks=-past_weeks)).toordinal()
        future_date = (sc_today() + datetime.timedelta(weeks=future_weeks)).toordinal()

        # Get all the shows that are not paused and are currently on air (from kjoconnor Fork)
        main_db_con = db.DBConnection()
        episode_list = main_db_con.select(
            "SELECT s.show_name, s.indexer_id, s.network, s.airs, s.runtime, "
            "e.indexerid, e.name, e.season, e.episode, e.description, e.airdate "
            "FROM tv_shows s "
            "JOIN tv_episodes e ON e.showid = s.indexer_id "
            "WHERE (s.status = 'Continuing' OR s.status = 'Returning Series') "
            "AND s.paused != '1' "
            "AND e.airdate >= ? AND e.airdate < ? "
            "ORDER BY s.indexer_id, e.season, e.episode",
            (past_date, future_date),
        )

        for episode in episode_list:
            air_date_time = network_timezones.parse_date_time(episode["airdate"], episode["airs"], episode["network"]).astimezone(datetime.timezone.utc)
            air_date_time_end = air_date_time + datetime.timedelta(minutes=try_int(episode["runtime"], 60))

            # Create event for episode
            ical_parts.append("BEGIN:VEVENT\r\n")
            ical_parts.append(f"DTSTART:{air_date_time.strftime('%Y%m%d')}T{air_date_time.strftime('%H%M%S')}Z\r\n")
            ical_parts.append(f"DTEND:{air_date_time_end.strftime('%Y%m%d')}T{air_date_time_end.strftime('%H%M%S')}Z\r\n")
            if settings.CALENDAR_ICONS:
                ical_parts.append("X-GOOGLE-CALENDAR-CONTENT-ICON:https://sickchill.github.io/images/ico/favicon-16.png\r\n")
                ical_parts.append("X-GOOGLE-CALENDAR-CONTENT-DISPLAY:CHIP\r\n")
            ical_parts.append(f"SUMMARY: {episode['show_name']} - {episode['season']}x{episode['episode']} - {episode['name']}\r\n")
            ical_parts.append(f"UID:SickChill-{sc_today().isoformat()}-{episode['show_name'].replace(' ', '-')}-S{episode['season']}E{episode['episode']}\r\n")
            ical_parts.append(f"DESCRIPTION:{episode['airs'] or '(Unknown airs)'} on {episode['network'] or 'Unknown network'}")
            if episode["description"]:
                ical_parts.append(f" \\n\\n {episode['description'].splitlines()[0]}")
            ical_parts.append("\r\nEND:VEVENT\r\n")

        # Ending the iCal
        ical_parts.append("END:VCALENDAR")

        return "".join(ical_parts)
