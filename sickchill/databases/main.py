import datetime
import sqlite3
from pathlib import Path

from sickchill import common, db, logger, settings
from sickchill.helper import helpers
from sickchill.helper.common import episode_num

MIN_DB_VERSION = 44
MAX_DB_VERSION = 44
# Full schema from InitialSchema CREATE + Add* migrations. Fresh DBs insert this;
# existing DBs may skip Add* execute() when columns already exist, leaving minor behind.
TARGET_DB_MAJOR = 44
TARGET_DB_MINOR = 9
# AddShowSize completed schema 44.8. Later migrations own any higher minor.
SHOW_SIZE_DB_MINOR = 8


class MainSanityCheck(db.DBSanityCheck):
    def check(self):
        self.fix_missing_table_indexes()
        self.fix_duplicate_shows()
        self.fix_duplicate_episodes()
        self.fix_orphan_episodes()
        self.check_episodes_without_number()
        # This is setting future skipped episodes to unaired, lets keep them skipped so people can pre-skip episodes.
        # Also, this potentially sets skipped episodes back to unaired if the airdate was temporarily incorrectly set by thetvdb
        # Then when the airdate is fixed, it is reset to wanted, even if a file exists, causing a re-download to occur.
        # self.fix_unaired_episodes()

        self.fix_episode_statuses()
        self.fix_invalid_airdates()
        self.fix_show_nfo_lang()
        self.convert_archived_to_compound()

    def convert_archived_to_compound(self):
        logger.debug(_("Checking for archived episodes not qualified"))

        sql_results = self.connection.select(
            "SELECT episode_id, showid, status, location, season, episode FROM tv_episodes WHERE status = ?", [common.ARCHIVED]
        )
        if sql_results:
            logger.warning(_("Found {count} shows with bare archived status, attempting automatic conversion...".format(count=len(sql_results))))

        for archivedEp in sql_results:
            fixed_status = common.Quality.compositeStatus(common.ARCHIVED, common.Quality.UNKNOWN)
            existing = archivedEp["location"] and Path(archivedEp["location"]).exists()
            if existing:
                quality = common.Quality.nameQuality(archivedEp["location"])
                fixed_status = common.Quality.compositeStatus(common.ARCHIVED, quality)

            old_status = common.statusStrings[common.ARCHIVED]
            new_status = common.statusStrings[fixed_status]
            archived_episode = archivedEp["showid"]
            ep = episode_num(archivedEp["season"], archivedEp["episode"])
            episode_id = archivedEp["episode_id"]
            location = archivedEp["location"] or "unknown location"
            result = ("NOT FOUND", "EXISTS")[bool(existing)]

            logger.info(
                _(
                    "Changing status from {old_status} to {new_status} for {archived_episode}: {ep} at {location} (File {result})".format(
                        old_status=old_status, new_status=new_status, archived_episode=archived_episode, ep=ep, location=location, result=result
                    )
                )
            )

            self.connection.action("UPDATE tv_episodes SET status = ? WHERE episode_id = ?", [fixed_status, episode_id])

    def fix_duplicate_shows(self, column="indexer_id"):
        sql_results = self.connection.select(f"SELECT show_id, {column}, COUNT({column}) as count FROM tv_shows GROUP BY {column} HAVING count > 1")

        for cur_duplicate in sql_results:
            logger.debug(
                _("Duplicate show detected! {column}: {dupe} count: {count}".format(column=column, dupe=cur_duplicate[column], count=cur_duplicate["count"]))
            )

            cur_dupe_results = self.connection.select(
                "SELECT show_id, " + column + " FROM tv_shows WHERE " + column + " = ? LIMIT ?", [cur_duplicate[column], int(cur_duplicate["count"]) - 1]
            )

            for cur_dupe_id in cur_dupe_results:
                logger.info(
                    _(
                        "Deleting duplicate show with {column}: {dupe} showid: {show}".format(
                            column=column, dupe=cur_dupe_id[column], show=cur_dupe_id["show_id"]
                        )
                    )
                )
                self.connection.action("DELETE FROM tv_shows WHERE show_id = ?", [cur_dupe_id["show_id"]])

    def fix_duplicate_episodes(self):
        sql_results = self.connection.select(
            "SELECT showid, season, episode, COUNT(showid) as count FROM tv_episodes GROUP BY showid, season, episode HAVING count > 1"
        )

        for cur_duplicate in sql_results:
            dupe_id = cur_duplicate["showid"]
            dupe_season = cur_duplicate["season"]
            dupe_episode = (cur_duplicate["episode"],)
            dupe_count = cur_duplicate["count"]
            logger.debug(
                _(
                    "Duplicate episode detected! showid: {dupe_id} season: {dupe_season} episode {dupe_episode} count: {dupe_count}".format(
                        dupe_id=dupe_id, dupe_season=dupe_season, dupe_episode=dupe_episode, dupe_count=dupe_count
                    )
                )
            )

            cur_dupe_results = self.connection.select(
                "SELECT episode_id FROM tv_episodes WHERE showid = ? AND season = ? and episode = ? ORDER BY episode_id DESC LIMIT ?",
                [cur_duplicate["showid"], cur_duplicate["season"], cur_duplicate["episode"], int(cur_duplicate["count"]) - 1],
            )

            for cur_dupe_id in cur_dupe_results:
                current_episode_id = cur_dupe_id["episode_id"]
                logger.info(_("Deleting duplicate episode with episode_id: {current_episode_id}".format(current_episode_id=current_episode_id)))
                self.connection.action("DELETE FROM tv_episodes WHERE episode_id = ?", [current_episode_id])

    def fix_orphan_episodes(self):
        # If the episode has no showid, it is never displayed and is not linked to a show.
        sql_results = self.connection.select("SELECT episode_id, showid FROM tv_episodes WHERE showid is NULL")

        for cur_orphan in sql_results:
            current_episode_id = cur_orphan["episode_id"]
            current_show_id = cur_orphan["showid"]
            logger.debug(
                _(
                    "Orphan episode detected! episode_id: {current_episode_id} showid: {current_show_id}".format(
                        current_episode_id=current_episode_id, current_show_id=current_show_id
                    )
                )
            )
            logger.info(_("Deleting orphan episode with episode_id: {current_episode_id}".format(current_episode_id=current_episode_id)))
            self.connection.action("DELETE FROM tv_episodes WHERE episode_id = ? AND showid IS NULL", [current_episode_id])

    def check_episodes_without_number(self):
        # Every episode has a season and an episode number (specials are season 0). A row without one cannot be
        # searched, shown or renamed, and is skipped everywhere. Report it only: the row may still link a real file.
        sql_results = self.connection.select(
            "SELECT e.episode_id, e.showid, e.season, e.episode, e.location, s.show_name FROM tv_episodes e "
            "LEFT JOIN tv_shows s ON s.indexer_id = e.showid WHERE e.season IS NULL OR e.episode IS NULL"
        )

        for row in sql_results:
            logger.warning(
                _(
                    "Episode row {episode_id} for {show_name} (showid {showid}) has no season or episode number "
                    "(season={season}, episode={episode}) and is ignored. File: {location}. "
                    "Delete the row or give it the correct numbers."
                ).format(
                    episode_id=row["episode_id"],
                    show_name=row["show_name"] or "an unknown show",
                    showid=row["showid"],
                    season=row["season"],
                    episode=row["episode"],
                    location=row["location"] or "none",
                )
            )

    def fix_missing_table_indexes(self):
        if not self.connection.select("PRAGMA index_info('idx_indexer_id')"):
            logger.info(_("Missing idx_indexer_id for TV Shows table detected!, fixing..."))
            self.connection.action("CREATE UNIQUE INDEX idx_indexer_id ON tv_shows(indexer_id);")

        if not self.connection.select("PRAGMA index_info('idx_tv_episodes_showid_airdate')"):
            logger.info(_("Missing idx_tv_episodes_showid_airdate for TV Episodes table detected!, fixing..."))
            self.connection.action("CREATE INDEX idx_tv_episodes_showid_airdate ON tv_episodes(showid, airdate);")

        if not self.connection.select("PRAGMA index_info('idx_showid')"):
            logger.info(_("Missing idx_showid for TV Episodes table detected!, fixing..."))
            self.connection.action("CREATE INDEX idx_showid ON tv_episodes (showid);")

        if not self.connection.select("PRAGMA index_info('idx_status')"):
            logger.info(_("Missing idx_status for TV Episodes table detected!, fixing..."))
            self.connection.action("CREATE INDEX idx_status ON tv_episodes (status, season, episode, airdate)")

        if not self.connection.select("PRAGMA index_info('idx_sta_epi_air')"):
            logger.info(_("Missing idx_sta_epi_air for TV Episodes table detected!, fixing..."))
            self.connection.action("CREATE INDEX idx_sta_epi_air ON tv_episodes (status, episode, airdate)")

        if not self.connection.select("PRAGMA index_info('idx_sta_epi_sta_air')"):
            logger.info(_("Missing idx_sta_epi_sta_air for TV Episodes table detected!, fixing..."))
            self.connection.action("CREATE INDEX idx_sta_epi_sta_air ON tv_episodes (season, episode, status, airdate)")

    def fix_unaired_episodes(self):
        """Disabled: incorrectly rewrote skipped/wanted episodes to unaired. See check()."""

    def fix_episode_statuses(self):
        sql_results = self.connection.select("SELECT episode_id, showid, location FROM tv_episodes WHERE status IS NULL")
        for cur_ep in sql_results:
            # If there is no location, use default_status_after rather than unknown
            fixed_status = settings.STATUS_DEFAULT_AFTER

            # if we have a location, set it to skipped, so it is not re-downloaded
            existing = cur_ep["location"] and Path(cur_ep["location"]).exists()
            if existing:
                # Try to figure out the quality from the location
                quality = common.Quality.nameQuality(cur_ep["location"])
                if quality == common.Quality.UNKNOWN:
                    # We never want to set unknown if we have a location
                    quality = settings.STATUS_DEFAULT_AFTER

                fixed_status = common.Quality.compositeStatus(common.DOWNLOADED, quality)

            new_status = common.statusStrings[fixed_status]
            show = cur_ep["showid"]
            ep = episode_num(cur_ep["season"], cur_ep["episode"])
            episode_id = cur_ep["episode_id"]
            location = cur_ep["location"] or "unknown location"
            result = ("NOT FOUND", "EXISTS")[bool(existing)]

            logger.info(
                _(
                    "MALFORMED episode status detected! Changing episode status from NULL to {new_status} for {show}: {ep} at {location} (File {result})".format(
                        new_status=new_status, show=show, ep=ep, location=location, result=result
                    )
                )
            )

            self.connection.action("UPDATE tv_episodes SET status = ? WHERE episode_id = ?", [fixed_status, episode_id])

    def fix_invalid_airdates(self):
        sql_results = self.connection.select("SELECT episode_id, showid FROM tv_episodes WHERE airdate >= ? OR airdate < 1", [datetime.date.max.toordinal()])

        for bad_airdate in sql_results:
            current_episode_id = bad_airdate["episode_id"]
            current_show_id = bad_airdate["showid"]
            logger.debug(
                _(
                    "Bad episode airdate detected! episode_id: {current_episode_id} showid: {current_show_id}".format(
                        current_episode_id=current_episode_id, current_show_id=current_show_id
                    )
                )
            )
            logger.info(_("Fixing bad episode airdate for episode_id: {current_episode_id}".format(current_episode_id=current_episode_id)))
            self.connection.action("UPDATE tv_episodes SET airdate = '1' WHERE episode_id = ?", [current_episode_id])

    def fix_show_nfo_lang(self):
        self.connection.action("UPDATE tv_shows SET lang = '' WHERE lang = 0 or lang = '0'")


def backup_database(full_path, version):
    logger.info("Backing up database before upgrade")
    if not helpers.backupVersionedFile(full_path, "{0}.{1}".format(*version)):
        logger.log_error_and_exit("Database backup failed, abort upgrading database")
    else:
        logger.info("Proceeding with upgrade")


# ======================
# = Main DB Migrations =
# ======================
# Add new migrations at the bottom of the list; subclass the previous migration.


class InitialSchema(db.SchemaUpgrade):
    def test(self):
        return self.has_table("db_version")

    def execute(self):
        if not self.has_table("tv_shows") and not self.has_table("db_version"):
            queries = [
                "CREATE TABLE db_version(db_version INTEGER, db_minor_version INTEGER);",
                "CREATE TABLE history(action NUMERIC, date NUMERIC, showid NUMERIC, season NUMERIC, episode NUMERIC, quality NUMERIC, resource TEXT, provider TEXT, version NUMERIC DEFAULT -1);",
                "CREATE TABLE imdb_info(indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id INTEGER, title TEXT, year NUMERIC, akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, rating TEXT, votes INTEGER, last_update NUMERIC);",
                "CREATE TABLE info(last_backlog NUMERIC, last_indexer NUMERIC, last_proper_search NUMERIC);",
                "CREATE TABLE scene_numbering(indexer TEXT, indexer_id INTEGER, season INTEGER, episode INTEGER, scene_season INTEGER, scene_episode INTEGER, absolute_number NUMERIC, scene_absolute_number NUMERIC, PRIMARY KEY(indexer_id, season, episode));",
                "CREATE TABLE tv_shows(show_id INTEGER PRIMARY KEY, indexer_id NUMERIC, indexer NUMERIC, show_name TEXT, location TEXT, network TEXT, genre TEXT, classification TEXT, runtime NUMERIC, quality NUMERIC, airs TEXT, status TEXT, flatten_folders NUMERIC, paused NUMERIC, startyear NUMERIC, air_by_date NUMERIC, lang TEXT, subtitles NUMERIC, notify_list TEXT, imdb_id TEXT, last_update_indexer NUMERIC, dvdorder NUMERIC, archive_firstmatch NUMERIC, rls_require_words TEXT, rls_ignore_words TEXT, sports NUMERIC, anime NUMERIC, scene NUMERIC, default_ep_status NUMERIC DEFAULT -1, sub_use_sr_metadata NUMERIC DEFAULT 0, rls_prefer_words TEXT, custom_name TEXT, seasons_order TEXT DEFAULT 'default', show_size NUMERIC DEFAULT 0);",
                "CREATE TABLE tv_episodes(episode_id INTEGER PRIMARY KEY, showid NUMERIC, indexerid NUMERIC, indexer TEXT, name TEXT, season NUMERIC, episode NUMERIC, description TEXT, airdate NUMERIC, hasnfo NUMERIC, hastbn NUMERIC, status NUMERIC, location TEXT, file_size NUMERIC, release_name TEXT, subtitles TEXT, subtitles_searchcount NUMERIC, subtitles_lastsearch TIMESTAMP, is_proper NUMERIC, scene_season NUMERIC, scene_episode NUMERIC, absolute_number NUMERIC, scene_absolute_number NUMERIC, version NUMERIC DEFAULT -1, release_group TEXT, last_update_indexer NUMERIC DEFAULT 0);",
                "CREATE TABLE blacklist (show_id INTEGER, range TEXT, keyword TEXT);",
                "CREATE TABLE whitelist (show_id INTEGER, range TEXT, keyword TEXT);",
                "CREATE TABLE xem_refresh (indexer TEXT, indexer_id INTEGER PRIMARY KEY, last_refreshed INTEGER);",
                "CREATE TABLE indexer_mapping (indexer_id INTEGER, indexer NUMERIC, mindexer_id INTEGER, mindexer NUMERIC, PRIMARY KEY (indexer_id, indexer));",
                "CREATE UNIQUE INDEX idx_indexer_id ON tv_shows(indexer_id);",
                "CREATE INDEX idx_showid ON tv_episodes(showid);",
                "CREATE INDEX idx_sta_epi_air ON tv_episodes(status, episode, airdate);",
                "CREATE INDEX idx_sta_epi_sta_air ON tv_episodes(season, episode, status, airdate);",
                "CREATE INDEX idx_status ON tv_episodes(status,season,episode,airdate);",
                "CREATE INDEX idx_tv_episodes_showid_airdate ON tv_episodes(showid, airdate);",
                "INSERT INTO db_version(db_version, db_minor_version) VALUES (44, 9);",
            ]
            for query in queries:
                self.connection.action(query)

        else:
            cur_db_version = self.get_db_version()

            if cur_db_version < MIN_DB_VERSION:
                logger.log_error_and_exit(
                    _(
                        "Your database version ({cur_db_version}) is too old to migrate from what this version of SickChill supports ({MIN_DB_VERSION}).\nUpgrade using a previous version (tag) build 496 to build 501 of SickChill first or remove database file to begin fresh.".format(
                            cur_db_version=cur_db_version, MIN_DB_VERSION=MIN_DB_VERSION
                        )
                    )
                )

            if cur_db_version > MAX_DB_VERSION:
                logger.log_error_and_exit(
                    _(
                        "Your database version ({cur_db_version}) has been incremented past what this version of SickChill supports ({MAX_DB_VERSION}).\nIf you have used other forks of SickChill, your database may be unusable due to their modifications.".format(
                            cur_db_version=cur_db_version, MAX_DB_VERSION=MAX_DB_VERSION
                        )
                    )
                )


class AddPreferWords(InitialSchema):
    """Adding column rls_prefer_words to tv_shows"""

    def test(self):
        return self.has_column("tv_shows", "rls_prefer_words")

    def execute(self):
        backup_database(self.connection.full_path, self.connection.version)

        logger.info("Adding column rls_prefer_words to tvshows")
        self.add_column("tv_shows", "rls_prefer_words", "TEXT", "")
        self.inc_minor_version()
        logger.info("Updated to: {0:d}.{1:d}".format(*self.connection.version))


class AddCustomNameToShow(AddPreferWords):
    """Adding column custom_name to tv_shows"""

    def test(self):
        return self.has_column("tv_shows", "custom_name")

    def execute(self):
        backup_database(self.connection.full_path, self.connection.version)

        logger.info("Adding column custom_name to tvshows")
        self.add_column("tv_shows", "custom_name", "TEXT", "")
        self.inc_minor_version()
        logger.info("Updated to: {0:d}.{1:d}".format(*self.connection.version))


class AddEpisodeLastUpdateIndexer(AddCustomNameToShow):
    """Adding column last_update_indexer to tv_episodes (TVDB episode lastUpdated unix time)."""

    def test(self):
        return self.has_column("tv_episodes", "last_update_indexer")

    def execute(self):
        backup_database(self.connection.full_path, self.connection.version)

        logger.info("Adding column last_update_indexer to tv_episodes")
        self.add_column("tv_episodes", "last_update_indexer", "NUMERIC", 0)
        self.inc_minor_version()
        logger.info("Updated to: {0:d}.{1:d}".format(*self.connection.version))


class AddSeasonsOrder(AddEpisodeLastUpdateIndexer):
    """TVDB season order slug (default/dvd/absolute/…); migrates from dvdorder boolean."""

    def test(self):
        return self.has_column("tv_shows", "seasons_order")

    def execute(self):
        backup_database(self.connection.full_path, self.connection.version)

        logger.info("Adding column seasons_order to tv_shows")
        self.add_column("tv_shows", "seasons_order", "TEXT", "default")
        # Preserve prior DVD checkbox selection
        self.connection.action("UPDATE tv_shows SET seasons_order = 'dvd' WHERE dvdorder = 1 OR dvdorder = '1'")
        self.connection.action("UPDATE tv_shows SET seasons_order = 'default' WHERE seasons_order IS NULL OR seasons_order = ''")
        self.inc_minor_version()
        logger.info("Updated to: {0:d}.{1:d}".format(*self.connection.version))


class AddShowSize(AddSeasonsOrder):
    """Stored show size (one file_size per episode location) on tv_shows."""

    def test(self):
        # Version is the completion marker so a pre-existing column does not skip backfill.
        major, minor = self.connection.version
        return major > TARGET_DB_MAJOR or (major == TARGET_DB_MAJOR and minor >= SHOW_SIZE_DB_MINOR)

    def execute(self):
        backup_database(self.connection.full_path, self.connection.version)

        if not self.has_column("tv_shows", "show_size"):
            logger.info("Adding column show_size to tv_shows")
            self.add_column("tv_shows", "show_size", "NUMERIC", 0)
        self.connection.action(
            "UPDATE tv_shows SET show_size = COALESCE(("
            "SELECT SUM(sizes.ep_size) FROM ("
            "SELECT showid, location, MAX(file_size) AS ep_size FROM tv_episodes "
            "WHERE IFNULL(location, '') != '' GROUP BY showid, location"
            ") AS sizes WHERE sizes.showid = tv_shows.indexer_id"
            "), 0)"
        )
        major, minor = self.connection.version
        if major == TARGET_DB_MAJOR and minor < SHOW_SIZE_DB_MINOR:
            self.inc_minor_version()
        logger.info("Updated to: {0:d}.{1:d}".format(*self.connection.version))


_IMDB_INFO_CREATE = (
    "CREATE TABLE {table} ("
    "indexer_id INTEGER PRIMARY KEY, imdb_id TEXT, tmdb_id INTEGER, title TEXT, year NUMERIC, "
    "akas TEXT, runtimes NUMERIC, genres TEXT, countries TEXT, country_codes TEXT, certificates TEXT, "
    "rating TEXT, votes INTEGER, last_update NUMERIC)"
)
_DIGIT_CERTIFICATES = "TRIM(IFNULL(certificates, '')) != '' AND TRIM(certificates) NOT GLOB '*[^0-9]*'"


def _tmdb_id_follows_imdb_id_in(connection, table) -> bool:
    """True when table.tmdb_id sits immediately after imdb_id."""
    if not connection.has_table(table) or not connection.has_column(table, "tmdb_id"):
        return False
    names = list(connection.table_info(table))
    try:
        return names.index("tmdb_id") == names.index("imdb_id") + 1
    except ValueError:
        return False


def _tmdb_id_follows_imdb_id(connection) -> bool:
    """True when imdb_info.tmdb_id sits immediately after imdb_id."""
    return _tmdb_id_follows_imdb_id_in(connection, "imdb_info")


def _table_row_count(connection, table) -> int:
    if not connection.has_table(table):
        return 0
    rows = connection.select(f"SELECT COUNT(*) AS n FROM [{table}]")
    if not rows:
        raise sqlite3.OperationalError(f"Failed to count rows in {table}")
    return int(rows[0]["n"] or 0)


def _inspected_column_names(connection, table) -> list[str]:
    """Return column names in table order. Raise when schema inspection fails."""
    columns = connection.table_info(table)
    if not columns:
        raise sqlite3.OperationalError(f"Failed to inspect schema of {table}")
    # has_column() repeats table_info(). A failed repeat must not look like a missing column.
    if not connection.has_column(table, next(iter(columns))):
        raise sqlite3.OperationalError(f"Failed to inspect schema of {table}")
    return list(columns)


def _columns_place_tmdb_id_after_imdb_id(columns) -> bool:
    try:
        return columns.index("tmdb_id") == columns.index("imdb_id") + 1
    except ValueError:
        return False


def _digit_certificates_remain(connection) -> bool:
    if not connection.has_table("imdb_info"):
        return False
    # COUNT(*) returns a row on success, including zero. An empty select is a failed read.
    rows = connection.select(f"SELECT COUNT(*) AS n FROM imdb_info WHERE {_DIGIT_CERTIFICATES}")
    if not rows:
        raise sqlite3.OperationalError("Failed to read digit certificates from imdb_info")
    return int(rows[0]["n"] or 0) > 0


def _staged_imdb_info_waiting(connection) -> bool:
    """True when a populated replacement is waiting and the active table is missing or empty."""
    if _table_row_count(connection, "imdb_info_new") <= 0:
        return False
    return not connection.has_table("imdb_info") or _table_row_count(connection, "imdb_info") == 0


def _restore_missing_staged_imdb_info(connection, staged_columns) -> None:
    """Copy staged rows whose indexer_id is absent from the active table."""
    active_columns = _inspected_column_names(connection, "imdb_info")
    if "tmdb_id" in staged_columns and "tmdb_id" not in active_columns:
        added = connection.action("ALTER TABLE imdb_info ADD COLUMN tmdb_id INTEGER")
        if not connection._write_succeeded(added):
            raise sqlite3.OperationalError("Failed to add tmdb_id before restoring staged imdb_info rows")
        active_columns = _inspected_column_names(connection, "imdb_info")

    copy_columns = [name for name in staged_columns if name in active_columns]
    if "indexer_id" not in copy_columns:
        raise sqlite3.OperationalError("Cannot restore staged imdb_info rows without indexer_id")

    column_sql = ", ".join(f"[{name}]" for name in copy_columns)
    inserted = connection.action(
        f"INSERT OR IGNORE INTO imdb_info ({column_sql}) SELECT {column_sql} FROM imdb_info_new WHERE indexer_id NOT IN (SELECT indexer_id FROM imdb_info)"
    )
    if not connection._write_succeeded(inserted):
        raise sqlite3.OperationalError("Failed to restore staged imdb_info rows")


def _recover_interrupted_imdb_info(connection) -> None:
    """Adopt imdb_info_new left by an interrupted 44.9 replacement."""
    if not connection.has_table("imdb_info_new"):
        return

    staged_columns = _inspected_column_names(connection, "imdb_info_new")
    staged_ready = _columns_place_tmdb_id_after_imdb_id(staged_columns)
    staged_rows = _table_row_count(connection, "imdb_info_new")
    if not staged_ready or staged_rows <= 0:
        connection.action("DROP TABLE IF EXISTS imdb_info_new")
        return

    if not connection.has_table("imdb_info"):
        logger.info("Recovering imdb_info from interrupted replacement")
        connection.action("ALTER TABLE imdb_info_new RENAME TO imdb_info")
        return

    if _table_row_count(connection, "imdb_info") == 0:
        logger.info("Recovering imdb_info from interrupted replacement")
        connection.mass_action(
            [
                ["BEGIN"],
                ["DROP TABLE imdb_info"],
                ["ALTER TABLE imdb_info_new RENAME TO imdb_info"],
            ]
        )
        return

    _restore_missing_staged_imdb_info(connection, staged_columns)
    connection.action("DROP TABLE IF EXISTS imdb_info_new")


def _full_schema_present(connection) -> bool:
    """True when all columns that define schema 44.9 are present."""
    columns_present = (
        connection.has_table("db_version")
        and connection.has_table("tv_shows")
        and connection.has_table("tv_episodes")
        and connection.has_table("imdb_info")
        and connection.has_column("tv_shows", "rls_prefer_words")
        and connection.has_column("tv_shows", "custom_name")
        and connection.has_column("tv_shows", "seasons_order")
        and connection.has_column("tv_shows", "show_size")
        and connection.has_column("tv_episodes", "last_update_indexer")
        and _tmdb_id_follows_imdb_id(connection)
    )
    return columns_present and not _digit_certificates_remain(connection)


class AddImdbInfoTmdbId(AddShowSize):
    """Store the TMDB series id on imdb_info, immediately after imdb_id."""

    def test(self):
        major, minor = self.connection.version
        version_ok = major > TARGET_DB_MAJOR or (major == TARGET_DB_MAJOR and minor >= TARGET_DB_MINOR)
        return _tmdb_id_follows_imdb_id(self.connection) and version_ok and not _digit_certificates_remain(self.connection)

    def execute(self):
        backup_database(self.connection.full_path, self.connection.version)
        _recover_interrupted_imdb_info(self.connection)

        if _staged_imdb_info_waiting(self.connection):
            logger.warning("Interrupted imdb_info replacement is still waiting; not advancing schema version")
            return

        if not self.has_table("imdb_info"):
            logger.info("Creating imdb_info with tmdb_id")
            self.connection.action(_IMDB_INFO_CREATE.format(table="imdb_info"))
        elif not _tmdb_id_follows_imdb_id(self.connection):
            logger.info("Adding column tmdb_id to imdb_info")
            tmdb_expr = (
                f"CASE WHEN IFNULL(tmdb_id, 0) != 0 THEN tmdb_id WHEN {_DIGIT_CERTIFICATES} THEN CAST(TRIM(certificates) AS INTEGER) ELSE 0 END"
                if self.has_column("imdb_info", "tmdb_id")
                else f"CASE WHEN {_DIGIT_CERTIFICATES} THEN CAST(TRIM(certificates) AS INTEGER) ELSE 0 END"
            )
            insert_sql = (
                "INSERT INTO imdb_info_new ("
                "indexer_id, imdb_id, tmdb_id, title, year, akas, runtimes, genres, countries, "
                "country_codes, certificates, rating, votes, last_update"
                ") SELECT indexer_id, imdb_id, "
                f"{tmdb_expr}, title, year, akas, runtimes, genres, countries, country_codes, "
                f"CASE WHEN {_DIGIT_CERTIFICATES} THEN '' ELSE certificates END, "
                "rating, votes, last_update FROM imdb_info"
            )
            # BEGIN keeps CREATE/INSERT/DROP/RENAME in one transaction. mass_action()
            # commits once and rolls back on failure; action() would commit each step.
            rebuilt = self.connection.mass_action(
                [
                    ["BEGIN"],
                    ["DROP TABLE IF EXISTS imdb_info_new"],
                    [_IMDB_INFO_CREATE.format(table="imdb_info_new")],
                    [insert_sql],
                    ["DROP TABLE imdb_info"],
                    ["ALTER TABLE imdb_info_new RENAME TO imdb_info"],
                ]
            )
            if not rebuilt or not _tmdb_id_follows_imdb_id(self.connection):
                logger.warning("imdb_info replacement did not finish; not advancing schema version")
                return
        elif _digit_certificates_remain(self.connection):
            updated = self.connection.action(
                "UPDATE imdb_info SET "
                "tmdb_id = CASE WHEN IFNULL(tmdb_id, 0) = 0 THEN CAST(TRIM(certificates) AS INTEGER) ELSE tmdb_id END, "
                "certificates = '' "
                f"WHERE {_DIGIT_CERTIFICATES}"
            )
            if not self.connection._write_succeeded(updated) or _digit_certificates_remain(self.connection):
                logger.warning("Digit certificates were not moved into tmdb_id; not advancing schema version")
                return

        if not _tmdb_id_follows_imdb_id(self.connection) or _digit_certificates_remain(self.connection) or _staged_imdb_info_waiting(self.connection):
            logger.warning("imdb_info schema is incomplete; not advancing schema version")
            return

        major, minor = self.connection.version
        if major == TARGET_DB_MAJOR and minor < TARGET_DB_MINOR:
            statement = "UPDATE db_version SET db_version = ?, db_minor_version = ?"
            self._require_version_write(self.connection.action(statement, [TARGET_DB_MAJOR, TARGET_DB_MINOR]), statement)
        logger.info("Updated to: {0:d}.{1:d}".format(*self.connection.version))


class ReconcileSchemaVersion(AddImdbInfoTmdbId):
    """
    Ensure db_version reflects the full schema (44.9).

    Add* migrations only call inc_minor_version() inside execute(). When a column
    already exists, test() skips execute and the stored minor can lag behind
    even though the schema matches InitialSchema's 44.9 CREATE.
    """

    def test(self):
        major, minor = self.connection.version
        if major != TARGET_DB_MAJOR:
            return True
        if minor >= TARGET_DB_MINOR:
            return True
        # Version is behind target — run execute only when schema is already complete.
        return not _full_schema_present(self.connection)

    def execute(self):
        if not _full_schema_present(self.connection):
            logger.warning("Database schema is incomplete; not reconciling version to {0:d}.{1:d}".format(TARGET_DB_MAJOR, TARGET_DB_MINOR))
            return

        major, minor = self.connection.version
        self.connection.action(
            "UPDATE db_version SET db_version = ?, db_minor_version = ?",
            [TARGET_DB_MAJOR, TARGET_DB_MINOR],
        )
        logger.info("Reconciled database version from {0:d}.{1:d} to {2:d}.{3:d} (full schema present)".format(major, minor, TARGET_DB_MAJOR, TARGET_DB_MINOR))
