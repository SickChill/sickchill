import os.path
import re
import sqlite3
import sys
import textwrap
import threading
import time
import traceback
import warnings
from contextlib import nullcontext
from pathlib import Path
from sqlite3 import OperationalError

from sickchill import logger, settings

db_cons = {}
db_locks = {}
db_wal_active = {}

DEFAULT_DB_CACHE_MB = 8
WAL_MMAP_SIZE = 268435456
# Stay under SQLite's default SQLITE_MAX_VARIABLE_NUMBER (999).
SQLITE_BIND_CHUNK = 400

_reader_registry_lock = threading.Lock()
_reader_connections = {}
_reader_generation = {}
_reader_local = threading.local()


def db_cache_kib():
    """Return the configured SQLite page cache size in KiB."""
    try:
        cache_mb = abs(int(getattr(settings, "DB_CACHE_SIZE", DEFAULT_DB_CACHE_MB)))
    except (TypeError, ValueError):
        cache_mb = DEFAULT_DB_CACHE_MB
    return (cache_mb or DEFAULT_DB_CACHE_MB) * 1024


def _pragma_value(connection, statement):
    row = connection.execute(statement).fetchone()
    if row is None:
        return None
    try:
        return row[0]
    except (IndexError, KeyError, TypeError):
        return row


def _journal_mode(connection):
    return str(_pragma_value(connection, "PRAGMA journal_mode") or "").lower()


def _use_delete_journal(connection, filename, cache_kib, reset_wal_pragmas=False):
    """Switch a connection out of WAL and report whether DELETE is actually in use."""
    try:
        # journal_mode persists in the database file, so a previous WAL open must be undone.
        if _journal_mode(connection) == "wal":
            connection.execute("PRAGMA journal_mode=DELETE")
        if reset_wal_pragmas:
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA temp_store=DEFAULT")
            connection.execute("PRAGMA mmap_size=0")
        connection.commit()
        mode = _journal_mode(connection)
    except Exception as error:
        logger.warning("Database %s could not leave WAL journal mode (%s)", filename, error)
        return False

    if mode != "delete":
        logger.warning("Database %s journal_mode is %s after requesting DELETE", filename, mode or "unknown")
        return False

    logger.info("Database %s using default journal mode, cache_size=%s KiB", filename, cache_kib)
    return True


def backup_sqlite_database(source_path, destination_path):
    """Write a self-contained SQLite snapshot, including committed WAL pages."""
    source_path = os.fspath(source_path)
    destination_path = os.fspath(destination_path)
    if not os.path.isfile(source_path):
        raise FileNotFoundError(source_path)

    destination_dir = os.path.dirname(destination_path)
    if destination_dir and not os.path.isdir(destination_dir):
        os.makedirs(destination_dir, exist_ok=True)
    if os.path.isfile(destination_path):
        os.remove(destination_path)

    source = sqlite3.connect(source_path, timeout=20)
    try:
        destination = sqlite3.connect(destination_path, timeout=20)
        try:
            source.backup(destination)
            destination.commit()
        finally:
            destination.close()
    except Exception:
        if os.path.isfile(destination_path):
            os.remove(destination_path)
        raise
    finally:
        source.close()


def sqlite_database_version_label(path):
    """Return major.minor from a SQLite backup, or None when db_version is missing."""
    connection = sqlite3.connect(os.fspath(path), timeout=20)
    try:
        table = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'db_version'").fetchone()
        if table is None:
            return None
        columns = {row[1] for row in connection.execute("PRAGMA table_info(db_version)")}
        major_row = connection.execute("SELECT db_version FROM db_version").fetchone()
        major = int(major_row[0]) if major_row and major_row[0] is not None else 0
        minor = 0
        if "db_minor_version" in columns:
            minor_row = connection.execute("SELECT db_minor_version FROM db_version").fetchone()
            minor = int(minor_row[0] or 0) if minor_row else 0
        return f"{major}.{minor}"
    finally:
        connection.close()


def configure_sqlite_connection(connection, full_path, filename):
    """Apply cache size, and optional WAL, on a fresh SQLite connection.

    WAL sidecar files are created after the first schema read, not by the
    journal_mode pragma alone. A failed WAL request falls back to DELETE.
    """
    basename = os.path.basename(str(filename))
    # Only sickchill.db (and future movie.db) get the user-configured cache.
    # cache.db / failed.db stay at SQLite’s default.
    apply_large_cache = basename in ("sickchill.db", "movies.db")

    cache_kib = db_cache_kib() if apply_large_cache else None
    enable_wal = bool(getattr(settings, "DB_ENABLE_WAL", False)) and basename != "failed.db"

    if cache_kib is not None:
        try:
            connection.execute(f"PRAGMA cache_size=-{cache_kib}")
        except Exception:
            if not enable_wal:
                return

    if not enable_wal:
        _use_delete_journal(connection, filename, cache_kib)
        return

    try:
        mode = str(_pragma_value(connection, "PRAGMA journal_mode=WAL") or "").lower()
        if mode != "wal":
            raise RuntimeError(f"journal_mode={mode or 'unknown'}")

        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA temp_store=MEMORY")
        connection.execute(f"PRAGMA mmap_size={WAL_MMAP_SIZE}")
        # Materialize -wal/-shm. SQLite does not create them until the database is read.
        connection.execute("PRAGMA user_version").fetchone()
        connection.commit()

        wal_path = full_path + "-wal"
        shm_path = full_path + "-shm"
        if not (os.path.isfile(wal_path) and os.path.isfile(shm_path)):
            raise RuntimeError("WAL files not created")

        logger.info("Database %s using journal_mode=WAL, cache_size=%s KiB", filename, cache_kib)
    except Exception as error:
        logger.warning(
            "WAL mode requested but unavailable for %s (%s); falling back to default journal mode",
            filename,
            error,
        )
        _use_delete_journal(connection, filename, cache_kib, reset_wal_pragmas=True)


def _log_sql(query):
    """Drop the source-code indentation around a query for logging; inner indentation is kept."""
    return textwrap.dedent(query).strip() if isinstance(query, str) else query


def _readonly_sqlite_uri(path):
    """Return a SQLite URI that opens ``path`` read-only."""
    return Path(path).resolve().as_uri() + "?mode=ro"


def _reader_handle(entry):
    """Return the SQLite connection stored in the reader registry."""
    if isinstance(entry, tuple):
        return entry[1]
    return entry


def _close_registered_reader(connection, name):
    closer = getattr(connection, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception as error:
            sys.stderr.write(f"Restore: unable to close database connection {name}: {error}\n")


def _discard_finished_readers_locked(filename):
    """Close readers whose worker threads have already exited. Caller holds the registry lock."""
    kept = []
    for entry in _reader_connections.get(filename, []):
        owner = entry[0] if isinstance(entry, tuple) else None
        connection = _reader_handle(entry)
        if owner is not None and owner.is_alive():
            kept.append(entry if isinstance(entry, tuple) else (owner, connection))
            continue
        _close_registered_reader(connection, filename)
    if kept:
        _reader_connections[filename] = kept
    else:
        _reader_connections.pop(filename, None)


def close_reader_connections(filename=None):
    """Close WAL reader connections so restore can replace database files."""
    with _reader_registry_lock:
        names = [filename] if filename is not None else list(_reader_connections)
        for name in names:
            for entry in _reader_connections.pop(name, []):
                _close_registered_reader(_reader_handle(entry), name)
            _reader_generation[name] = _reader_generation.get(name, 0) + 1
            if filename is None:
                db_wal_active.pop(name, None)
        if filename is None:
            db_wal_active.clear()


def iter_bind_chunks(values, chunk_size=None):
    """Yield slices of ``values`` that stay under SQLite's bind-parameter limit."""
    if chunk_size is None:
        chunk_size = SQLITE_BIND_CHUNK
    values = list(values)
    for start in range(0, len(values), chunk_size):
        yield values[start : start + chunk_size]


def close_all_database_connections():
    """Close cached writer handles and WAL readers."""
    close_reader_connections()
    for filename, connection in list(db_cons.items()):
        closer = getattr(connection, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception as error:
                sys.stderr.write(f"Restore: unable to close database connection {filename}: {error}\n")
        db_cons.pop(filename, None)
        db_locks.pop(filename, None)
        db_wal_active.pop(filename, None)


def db_full_path(filename="sickchill.db", suffix=None):
    """
    @param filename: The sqlite database filename to use. If not specified,
                     will be made to be sickchill.db
    @param suffix: The suffix to append to the filename. A "." will be added
                   automatically, i.e. suffix="v0" will make filename.db.v0
    @return: the correct location of the database file.
    """
    if suffix:
        filename = "{0}.{1}".format(filename, suffix)
    # An empty DATA_DIR joins to a relative path and sqlite creates the file in
    # the working directory. That stray database then becomes the data dir.
    if not settings.DATA_DIR:
        raise RuntimeError("DATA_DIR is not set; refusing to open a database in the working directory")
    return os.path.join(settings.DATA_DIR, filename)


class DBConnection(object):
    MAX_ATTEMPTS = 5

    def __init__(self, filename="sickchill.db", suffix=None, row_type=None):
        self.filename = filename
        self.suffix = suffix
        self.row_type = row_type
        self.full_path = db_full_path(self.filename, self.suffix)

        if filename == "sickchill.db" and not os.path.isfile(self.full_path):
            sickbeard_db = db_full_path("sickbeard.db", suffix)
            if os.path.isfile(sickbeard_db):
                os.rename(sickbeard_db, self.full_path)

        try:
            if self.filename not in db_cons or not db_cons[self.filename]:
                db_locks[self.filename] = threading.Lock()
                close_reader_connections(self.filename)

                self.connection = sqlite3.connect(self.full_path, timeout=20, check_same_thread=False)
                configure_sqlite_connection(self.connection, self.full_path, self.filename)
                db_cons[self.filename] = self.connection
                db_wal_active[self.filename] = _journal_mode(self.connection) == "wal"
            else:
                self.connection = db_cons[self.filename]

            # start off row factory configured as before out of
            # paranoia but wait to do so until other potential users
            # of the shared connection are done using
            # it... technically not required as row factory is reset
            # in all the public methods after the lock has been
            # acquired
            with db_locks[self.filename]:
                self._set_row_factory()

        except OperationalError:
            logger.warning(_("Please check your database owner/permissions: {db_filename}").format(db_filename=self.full_path))
        except Exception as error:
            self._error_log_helper(error, logger.ERROR, locals(), None, "DBConnection.__init__")
            raise

    def _error_log_helper(self, exception, severity, local_variables, attempts, called_method):
        if attempts in (0, self.MAX_ATTEMPTS):  # Only log the first try and the final failure
            prefix = ("Database", "Fatal")[severity == logger.ERROR]
            logger.log(
                severity,
                _("{exception_severity} error executing query with {method} in database {db_location}: {exception}").format(
                    db_location=self.full_path, method=called_method, exception_severity=prefix, exception=exception
                ),
            )

            # Let's print out all the arguments, so we can debug this better
            logger.info(traceback.format_exc())
            logger.info(_("If this happened in cache.db, you can safely stop SickChill, and delete the cache.db file without losing any data"))
            logger.info(
                _("Here are the arguments that were passed to this function (This is what the developers need to know): {local_variables}").format(
                    local_variables=local_variables
                )
            )

    @staticmethod
    def _is_locked_or_denied(exception):
        return (
            _("unable to open database file") in exception.args[0]
            or _("database is locked") in exception.args[0]
            or "unable to open database file" in exception.args[0]
            or "database is locked" in exception.args[0]
        )

    def _set_row_factory(self, connection=None):
        """
        once lock is acquired we can configure the connection for
        this particular instance of DBConnection
        """
        target = self.connection if connection is None else connection
        if self.row_type == "dict":
            target.row_factory = DBConnection._dict_factory
        else:
            target.row_factory = sqlite3.Row

    def _execute(self, query, args=None, fetchall=False, fetchone=False, connection=None):
        """
        Executes DB query

        :param query: Query to execute
        :param args: Arguments in query
        :param fetchall: Boolean to indicate all results must be fetched
        :param fetchone: Boolean to indicate one result must be fetched (to walk results for instance)
        :param connection: Optional SQLite connection; defaults to the shared writer
        :return: query results
        """
        target = self.connection if connection is None else connection
        try:
            if not args:
                sql_results = target.cursor().execute(query)
            else:
                sql_results = target.cursor().execute(query, args)
            if fetchall:
                return sql_results.fetchall()
            elif fetchone:
                return sql_results.fetchone()
            else:
                return sql_results
        except Exception:
            raise

    def _wal_reader_connection(self):
        """Return a thread-local read-only WAL connection, or None when readers are unavailable."""
        if not db_wal_active.get(self.filename):
            return None
        if not db_cons.get(self.filename):
            return None

        with _reader_registry_lock:
            _discard_finished_readers_locked(self.filename)

        generation = _reader_generation.get(self.filename, 0)
        local_map = getattr(_reader_local, "connections", None)
        if local_map is None:
            local_map = {}
            _reader_local.connections = local_map

        cached = local_map.get(self.filename)
        if cached and cached[0] == generation:
            return cached[1]

        try:
            reader = sqlite3.connect(_readonly_sqlite_uri(self.full_path), uri=True, timeout=20, check_same_thread=False)
            reader.execute("PRAGMA query_only=ON")
            reader.execute("PRAGMA busy_timeout=20000")
            basename = os.path.basename(str(self.filename))
            if basename in ("sickchill.db", "movies.db"):
                reader.execute(f"PRAGMA cache_size=-{db_cache_kib()}")
            reader.execute(f"PRAGMA mmap_size={WAL_MMAP_SIZE}")
        except Exception as error:
            logger.debug("WAL reader unavailable for %s (%s); using the writer connection", self.filename, error)
            return None

        with _reader_registry_lock:
            if _reader_generation.get(self.filename, 0) != generation or not db_wal_active.get(self.filename):
                reader.close()
                return None
            _reader_connections.setdefault(self.filename, []).append((threading.current_thread(), reader))
        local_map[self.filename] = (generation, reader)
        return reader

    def _end_read_transaction(self, connection, started_transaction):
        """Release a snapshot opened by this read without committing a write."""
        if started_transaction and connection is not None and getattr(connection, "in_transaction", False):
            connection.rollback()

    def _read(self, query, args=None, fetchall=False, fetchone=False):
        """
        Execute a read-only query without committing.

        WAL databases use a thread-local reader so selects can run beside writes.
        Other connections keep the shared writer lock and end the read snapshot
        with rollback instead of commit.
        """
        if query is None:
            return

        assert not (fetchall and fetchone), _("Cannot fetch all and only one at the same time!")

        sql_results = []
        attempt = 0
        reader = self._wal_reader_connection()
        succeeded = False

        while attempt < self.MAX_ATTEMPTS:
            connection = reader if reader is not None else self.connection
            lock = nullcontext() if reader is not None else db_locks[self.filename]
            started_transaction = False
            try:
                with lock:
                    try:
                        self._set_row_factory(connection)
                        started_transaction = not bool(getattr(connection, "in_transaction", False))
                        if settings.DBDEBUG:
                            if args is None:
                                logger.log(logger.DB, self.filename + ": " + _log_sql(query))
                            else:
                                logger.log(logger.DB, "{filename}: {query} with args {args}".format(filename=self.filename, query=_log_sql(query), args=args))

                        sql_results = self._execute(query, args, fetchall=fetchall, fetchone=fetchone, connection=connection)
                        self._end_read_transaction(connection, started_transaction)
                    except Exception:
                        self._end_read_transaction(connection, started_transaction)
                        raise
                succeeded = True
                break
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as error:
                sql_results = []
                severity = (logger.ERROR, logger.WARNING)[self._is_locked_or_denied(error) and attempt < self.MAX_ATTEMPTS]
                self._error_log_helper(error, severity, locals(), attempt, "db.select")
                if severity == logger.ERROR:
                    raise
                time.sleep(1)
                if reader is not None:
                    reader = self._wal_reader_connection()
            except Exception as error:
                sql_results = []
                self._error_log_helper(error, logger.ERROR, locals(), attempt, "db.select")
                raise

            attempt += 1

        if not succeeded:
            return None

        return sql_results

    @staticmethod
    def _write_succeeded(result) -> bool:
        """True when a write executed.

        action() returns a cursor after a committed write. An empty list means
        the retry loop gave up, which is not a successful write. Selects are
        not checked here: an empty list is a real result for them.
        """
        return result is not None and not isinstance(result, list)

    def get_db_version(self):
        """
        Fetch major database version

        :return: Integer indicating current DB major version
        """
        if self.has_column("db_version", "db_minor_version"):
            warnings.warn("Deprecated: Use the version property", DeprecationWarning)
        return self.get_db_major_version()

    def get_db_major_version(self):
        """
        Fetch database version

        :return: Integer indicating current DB version
        """
        try:
            result = int(self.select_one("SELECT db_version FROM db_version")[0])
            return result
        except Exception:
            return 0

    def get_db_minor_version(self):
        """
        Fetch database version

        :return: Integer indicating current DB major version
        """
        try:
            result = int(self.select_one("SELECT db_minor_version FROM db_version")[0])
            return result
        except Exception:
            print("ERROR GETTING MINOR!")
            return 0

    @property
    def version(self):
        """The database version

        :return: A tuple containing the major and minor versions
        """
        # return tuple(self.select_one("SELECT * FROM db_version"))
        return self.get_db_major_version(), self.get_db_minor_version()

    def mass_action(self, query_list=None, log_transaction=False, fetchall=False):
        # type: (list, bool, bool) -> List[sqlite3.Row]
        """
        Execute multiple queries

        :param query_list: list of queries
        :param log_transaction: Boolean to wrap all in one transaction
        :param fetchall: Boolean, when using a select query force returning all results
        :return: list of results
        """

        assert hasattr(query_list, "__iter__"), _("You passed a non-iterable to mass_action: {0!r}").format(query_list)

        # remove None types
        query_list = [i for i in query_list if i]

        sql_results = []
        attempt = 0

        with db_locks[self.filename]:
            self._set_row_factory()
            while attempt <= self.MAX_ATTEMPTS:
                try:
                    log_level = (logger.DB, logger.DEBUG)[log_transaction]
                    for qu in query_list:
                        if len(qu) == 1:
                            logger.log(log_level, _("{filename}: {query}").format(filename=self.filename, query=_log_sql(qu[0])))
                            sql_results.append(self._execute(qu[0], fetchall=fetchall))
                        elif len(qu) > 1:
                            logger.log(log_level, _("{filename}: {query} with args {args}").format(filename=self.filename, query=_log_sql(qu[0]), args=qu[1]))
                            sql_results.append(self._execute(qu[0], qu[1], fetchall=fetchall))
                    self.connection.commit()
                    logger.log(log_level, _("Transaction with {count:d} of queries executed successfully").format(count=len(query_list)))

                    # finished
                    break
                except (sqlite3.OperationalError, sqlite3.DatabaseError) as error:
                    sql_results = []  # Reset results because of rollback
                    if self.connection:
                        self.connection.rollback()
                    severity = (logger.ERROR, logger.WARNING)[self._is_locked_or_denied(error) and attempt < self.MAX_ATTEMPTS]
                    self._error_log_helper(error, severity, locals(), attempt, "db.mass_action")
                    if severity == logger.ERROR:
                        raise
                    time.sleep(1)
                except Exception as error:
                    sql_results = []
                    if self.connection:
                        self.connection.rollback()
                    self._error_log_helper(error, logger.ERROR, locals(), attempt, "db.mass_action")
                    raise

                attempt += 1
            return sql_results

    def action(self, query, args=None, fetchall=False, fetchone=False):
        """
        Execute single query

        :param query: Query string
        :param args: Arguments to query string
        :param fetchall: Boolean to indicate all results must be fetched
        :param fetchone: Boolean to indicate one result must be fetched (to walk results for instance)
        :return: query results
        """
        if query is None:
            return

        assert not (fetchall and fetchone), _("Cannot fetch all and only one at the same time!")

        sql_results = []
        attempt = 0

        with db_locks[self.filename]:
            self._set_row_factory()
            while attempt < self.MAX_ATTEMPTS:
                try:
                    if settings.DBDEBUG:
                        if args is None:
                            logger.log(logger.DB, self.filename + ": " + _log_sql(query))
                        else:
                            logger.log(logger.DB, "{filename}: {query} with args {args}".format(filename=self.filename, query=_log_sql(query), args=args))

                    sql_results = self._execute(query, args, fetchall=fetchall, fetchone=fetchone)
                    self.connection.commit()

                    # get out of the connection attempt loop since we were successful
                    break
                except (sqlite3.OperationalError, sqlite3.DatabaseError) as error:
                    sql_results = []  # Reset results because of rollback
                    if self.connection:
                        self.connection.rollback()

                    severity = (logger.ERROR, logger.WARNING)[self._is_locked_or_denied(error) and attempt < self.MAX_ATTEMPTS]
                    self._error_log_helper(error, severity, locals(), attempt, "db.action")
                    if severity == logger.ERROR:
                        raise
                    time.sleep(1)
                except Exception as error:
                    sql_results = []
                    if self.connection:
                        self.connection.rollback()
                    self._error_log_helper(error, logger.ERROR, locals(), attempt, "db.action")
                    raise

                attempt += 1

            return sql_results

    def select(self, query, args=None):
        """
        Perform single select query on database

        :param query: query string
        :param args:  arguments to query string
        :return: query results
        """

        sql_results = self._read(query, args, fetchall=True)

        if sql_results is None:
            return []

        return sql_results

    def try_select(self, query, args=None):
        """Return select rows, or None when the read failed after retries."""
        return self._read(query, args, fetchall=True)

    def select_one(self, query, args=None):
        """
        Perform single select query on database, returning one result

        :param query: query string
        :param args: arguments to query string
        :return: query results
        """
        sql_results = self._read(query, args, fetchone=True)

        if sql_results is None:
            return []

        return sql_results

    @staticmethod
    def _assignment_clause(my_dict, separator):
        return separator.join(["{} = ?".format(x) for x in my_dict])

    def _upsert_statements(self, table_name, value_dict, key_dict):
        assert None not in list(key_dict.values()), _("Control dict to upsert cannot have values of None!")

        update = None
        if key_dict:
            # language=TEXT
            query = "UPDATE [{table}] SET {pairs} WHERE {control}".format(
                table=table_name,
                pairs=self._assignment_clause(value_dict, ", "),
                control=self._assignment_clause(key_dict, " AND "),
            )
            update = (query, list(value_dict.values()) + list(key_dict.values()))

        keys = list(value_dict) + list(key_dict)
        # language=TEXT
        insert_query = "INSERT INTO '{table}' ({columns}) VALUES ({replacements})".format(
            table=table_name,
            columns=", ".join(keys),
            replacements=", ".join(["?"] * len(keys)),
        )
        insert = (insert_query, list(value_dict.values()) + list(key_dict.values()))
        return update, insert

    @staticmethod
    def _cache_value(row, field):
        try:
            return row[field]
        except (KeyError, IndexError, TypeError):
            return None

    @classmethod
    def _release_rank(cls, row):
        """Timestamp of a cached release. An equal timestamp is still a later write."""

        def as_int(value):
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0

        return as_int(cls._cache_value(row, "time"))

    @staticmethod
    def _normalize_release_identity(provider, name, indexerid, season, episodes):
        try:
            indexerid = int(indexerid)
        except (TypeError, ValueError):
            pass
        try:
            season = int(season)
        except (TypeError, ValueError):
            pass
        return (provider, name, indexerid, season, episodes)

    @classmethod
    def _release_identity(cls, value_dict):
        fields = ("provider", "name", "indexerid", "season", "episodes")
        if any(value_dict.get(field) is None for field in fields) or value_dict.get("url") is None:
            return None
        return cls._normalize_release_identity(*(value_dict[field] for field in fields))

    @classmethod
    def _incoming_release_wins(cls, value_dict, stored_rows):
        """True when this row should be written.

        A new download URL replaces stored copies when its timestamp is at least as new.
        An equal timestamp is a later write of that instant, so it wins even with fewer
        seeders. An older timestamp leaves the stored release alone. Rows without a
        release identity fall through to a normal upsert.
        """
        if cls._release_identity(value_dict) is None:
            return True

        incoming = cls._release_rank(value_dict)
        return all(incoming >= cls._release_rank(row) for row in stored_rows or [])

    def _load_release_state(self, query_list):
        """Load cached release rows for the providers in ``query_list`` once."""
        providers = []
        seen = set()
        for values, _control in query_list:
            provider = values.get("provider")
            if provider is None or provider in seen:
                continue
            seen.add(provider)
            providers.append(provider)

        state = {}
        for chunk in iter_bind_chunks(providers):
            placeholders = ",".join(["?"] * len(chunk))
            rows = self._execute(
                "SELECT provider, name, indexerid, season, episodes, url, time FROM results WHERE provider IN ({0})".format(placeholders),
                chunk,
                fetchall=True,
            )
            for row in rows or []:
                key = self._normalize_release_identity(
                    self._cache_value(row, "provider"),
                    self._cache_value(row, "name"),
                    self._cache_value(row, "indexerid"),
                    self._cache_value(row, "season"),
                    self._cache_value(row, "episodes"),
                )
                state.setdefault(key, []).append(row)
        return state

    def _load_url_owners(self, query_list):
        """Load current owners of incoming URLs across every provider."""
        urls = []
        seen = set()
        for values, _control in query_list:
            url = values.get("url")
            if url is None or url in seen:
                continue
            seen.add(url)
            urls.append(url)

        identities = {}
        for chunk in iter_bind_chunks(urls):
            placeholders = ",".join(["?"] * len(chunk))
            rows = self._execute(
                "SELECT provider, name, indexerid, season, episodes, url FROM results WHERE url IN ({0})".format(placeholders),
                chunk,
                fetchall=True,
            )
            for row in rows or []:
                url = self._cache_value(row, "url")
                if url is None:
                    continue
                key = self._normalize_release_identity(
                    self._cache_value(row, "provider"),
                    self._cache_value(row, "name"),
                    self._cache_value(row, "indexerid"),
                    self._cache_value(row, "season"),
                    self._cache_value(row, "episodes"),
                )
                identities.setdefault(url, set()).add(key)
        return identities

    @classmethod
    def _release_url_identities(cls, state):
        identities = {}
        for key, rows in (state or {}).items():
            for row in rows or []:
                url = cls._cache_value(row, "url")
                if url is None:
                    continue
                identities.setdefault(url, set()).add(key)
        return identities

    @staticmethod
    def _remember_url_identity(url_identities, value_dict, identity):
        url = value_dict.get("url")
        if url is None or identity is None:
            return
        url_identities.setdefault(url, set()).add(identity)

    @staticmethod
    def _url_used_by_other_release(url_identities, url, identity):
        for owner in url_identities.get(url, ()):
            if owner != identity:
                return True
        return False

    @classmethod
    def _forget_displaced_release_url(cls, state, url, identity):
        """Drop a transferred URL from the prior owner's cached rank."""
        if url is None:
            return
        for key in list(state):
            if key == identity:
                continue
            remaining = [row for row in state.get(key) or [] if cls._cache_value(row, "url") != url]
            if remaining:
                state[key] = remaining
            else:
                state.pop(key, None)

    @staticmethod
    def _remember_release_write(state, value_dict):
        key = DBConnection._release_identity(value_dict)
        if key is None:
            return
        state[key] = [{"url": value_dict.get("url"), "time": value_dict.get("time")}]

    @staticmethod
    def _stale_release_delete(value_dict):
        """Drop older copies of one cached release so a new download URL replaces them.

        The results table is unique on url. A provider that rotates that URL, such as
        Jackett's encrypted ``path`` token, would otherwise insert another row.
        """
        fields = ("provider", "name", "indexerid", "season", "episodes", "url")
        if any(value_dict.get(field) is None for field in fields):
            return None
        return (
            "DELETE FROM results WHERE provider = ? AND name = ? AND indexerid = ? AND season = ? AND episodes = ? AND url != ?",
            [value_dict[field] for field in fields],
        )

    def _apply_upsert(self, table_name, value_dict, key_dict, execute):
        """Run UPDATE then INSERT. ``execute`` must not commit; the caller owns the transaction."""
        update, insert = self._upsert_statements(table_name, value_dict, key_dict)
        if update:
            updated = execute(update[0], update[1])
            if not self._write_succeeded(updated):
                logger.warning(_("Upsert failed for {table}").format(table=table_name))
                return False
            # rowcount is this statement only. total_changes includes every write on the shared connection.
            if updated.rowcount:
                return True

        inserted = execute(insert[0], insert[1])
        if not self._write_succeeded(inserted):
            logger.warning(_("Upsert failed for {table}").format(table=table_name))
            return False
        return True

    def mass_upsert(self, table_name, query_list, log_transaction=False, replace_same_release=False):
        # type: (str, List[tuple, list], bool, bool) -> bool
        """
        Update or insert every row in one transaction.

        :param table_name: name of table to upsert
        :param query_list: list of (value_dict, key_dict) pairs
        :param log_transaction: Boolean to log each statement at debug
        :param replace_same_release: For the results cache, delete other URLs of the same release first
        :return: True when every upsert wrote a row
        """
        if not query_list:
            return True

        log_level = (logger.DB, logger.DEBUG)[log_transaction]
        succeeded = True
        attempt = 0

        with db_locks[self.filename]:
            self._set_row_factory()
            while attempt <= self.MAX_ATTEMPTS:
                succeeded = True
                try:
                    release_state = self._load_release_state(query_list) if replace_same_release else {}
                    url_identities = self._release_url_identities(release_state)
                    if replace_same_release:
                        for url, owners in self._load_url_owners(query_list).items():
                            url_identities.setdefault(url, set()).update(owners)
                    pending = []
                    winner_index = {}
                    for values, control in query_list:
                        logger.log(log_level, _("{filename}: {query} [{control}]").format(filename=self.filename, query=values, control=control))
                        identity = self._release_identity(values) if replace_same_release else None
                        if identity is not None:
                            if not self._incoming_release_wins(values, release_state.get(identity, [])):
                                continue
                            self._forget_displaced_release_url(release_state, values.get("url"), identity)
                            self._remember_release_write(release_state, values)
                            self._remember_url_identity(url_identities, values, identity)
                            previous = winner_index.get(identity)
                            if previous is not None:
                                previous_url = pending[previous][0].get("url")
                                # Keep a transfer write when another release owns or wrote that URL.
                                # Dropping it would leave the shared URL under the earlier release
                                # after this release rotates to a replacement URL.
                                if not self._url_used_by_other_release(url_identities, previous_url, identity):
                                    pending[previous] = None
                            winner_index[identity] = len(pending)
                            pending.append((values, control, True))
                            continue
                        pending.append((values, control, False))

                    for entry in pending:
                        if entry is None:
                            continue
                        values, control, replace_release = entry
                        if replace_release:
                            stale = self._stale_release_delete(values)
                            if stale:
                                self._execute(stale[0], stale[1])
                        if not self._apply_upsert(table_name, values, control, self._execute):
                            succeeded = False
                    self.connection.commit()
                    logger.log(log_level, _("Transaction with {count:d} upserts executed successfully").format(count=len(query_list)))
                    break
                except (sqlite3.OperationalError, sqlite3.DatabaseError) as error:
                    succeeded = False
                    if self.connection:
                        self.connection.rollback()
                    severity = (logger.ERROR, logger.WARNING)[self._is_locked_or_denied(error) and attempt < self.MAX_ATTEMPTS]
                    self._error_log_helper(error, severity, locals(), attempt, "db.mass_upsert")
                    if severity == logger.ERROR:
                        raise
                    time.sleep(1)
                except Exception as error:
                    if self.connection:
                        self.connection.rollback()
                    self._error_log_helper(error, logger.ERROR, locals(), attempt, "db.mass_upsert")
                    raise

                attempt += 1

        return succeeded

    def upsert(self, table_name, value_dict, key_dict):
        """
        Update values, or if no updates done, insert values

        :param table_name: table to update/insert
        :param value_dict: values in table to update/insert
        :param key_dict:  columns in table to update/insert
        :return: True when this call's update changed a row or its insert executed.
            False when that write did not run. Fatal database errors still raise.
        """
        return self._apply_upsert(table_name, value_dict, key_dict, self.action)

    def table_info(self, table_name):
        """
        Return information on a database table

        :param table_name: name of table
        :return: array of name/type info
        """
        return {column["name"]: {"type": column["type"]} for column in self.select("PRAGMA table_info(`{0}`)".format(table_name))}

    @staticmethod
    def _dict_factory(cursor, row):
        return {col[0]: row[idx] for idx, col in enumerate(cursor.description)}

    def has_table(self, table_name):
        """
        Check if a table exists in database

        :param table_name: table name to check
        :return: True if table exists, False if it does not
        """
        return len(self.select("SELECT 1 FROM sqlite_master WHERE name = ?;", (table_name,))) > 0

    def has_column(self, table_name, column):
        """
        Check if a table has a column

        :param table_name: Table to check
        :param column: Column to check for
        :return: True if column exists, False if it does not
        """
        return column in self.table_info(table_name)

    def has_index(self, index_name):
        """
        Check if a table has an index

        :param index_name: Index to check
        :return: True if column exists, False if it does not
        """
        return len(self.select("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ?", [index_name])) > 0

    def add_column(self, table, column, col_type="NUMERIC", default=0):
        """
        Adds a column to a table, default column type is NUMERIC

        :param table: Table to add column too
        :param column: Column name to add
        :param col_type: Column type to add
        :param default: Default value for column
        :return: True when the column was added and its default was written.
            False when either write did not run. Fatal database errors still raise.
        """

        # language=TEXT
        altered = self.action("ALTER TABLE [{0}] ADD {1} {2}".format(table, column, col_type))
        if not self._write_succeeded(altered):
            logger.warning(_("Failed to add column {column} to {table}").format(column=column, table=table))
            return False
        # language=TEXT
        updated = self.action("UPDATE [{0}] SET {1} = ?".format(table, column), (default,))
        if not self._write_succeeded(updated):
            logger.warning(_("Failed to set the default for {column} on {table}").format(column=column, table=table))
            return False
        return True


def sanity_check_database(connection, sanity_check):
    sanity_check(connection).check()


class DBSanityCheck(object):
    def __init__(self, connection):
        self.connection = connection

    def check(self):
        pass


# ===============
# = Upgrade API =
# ===============


def upgrade_database(connection, schema):
    """
    Perform database upgrade and provide logging

    :param connection: Existing DB Connection to use
    :param schema: New schema to upgrade to
    """
    logger.debug("Checking database structure..." + connection.filename)
    if _process_upgrade(connection, schema):
        try:
            connection.action("ANALYZE")
        except Exception as error:
            logger.debug("ANALYZE skipped for %s: %s", connection.filename, error)


def pretty_name(class_name):
    return " ".join([x.group() for x in re.finditer("([A-Z])([a-z0-9]+)", class_name)])


def _process_upgrade(connection, upgrade_class):
    instance = upgrade_class(connection)
    upgraded = False
    # logger.debug("Checking " + pretty_name(upgrade_class.__name__) + " database upgrade")
    if not instance.test():
        logger.debug("Database upgrade required: " + pretty_name(upgrade_class.__name__))
        try:
            instance.execute()
        except Exception as error:
            logger.exception(f"Error in {upgrade_class.__name__}: {error}")
            raise

        logger.debug(f"{upgrade_class.__name__} upgrade completed")
        upgraded = True
    # else:
    #     logger.debug(f"{upgrade_class.__name__} upgrade not required")

    for upgradeSubClass in upgrade_class.__subclasses__():
        upgraded = _process_upgrade(connection, upgradeSubClass) or upgraded
    return upgraded


# Base migration class. All future DB changes should be subclassed from this class
class SchemaUpgrade(object):
    def __init__(self, connection):
        self.connection = connection

    def has_table(self, table_name):
        return self.connection.has_table(table_name=table_name)

    def has_column(self, table_name, column):
        return self.connection.has_column(table_name=table_name, column=column)

    def has_index(self, index_name):
        return self.connection.has_index(index_name=index_name)

    def add_column(self, table, column, col_type="NUMERIC", default=0):
        return self.connection.add_column(table=table, column=column, col_type=col_type, default=default)

    def get_db_version(self):
        return self.connection.get_db_version()

    def _require_version_write(self, result, statement):
        if not self.connection._write_succeeded(result):
            raise sqlite3.OperationalError(f"Failed to update db_version: {statement}")

    def increment_db_version(self):
        new_version = self.get_db_version() + 1
        statement = "UPDATE db_version SET db_version = ?"
        self._require_version_write(self.connection.action(statement, [new_version]), statement)
        return new_version

    def inc_major_version(self):
        major_version, minor_version = self.connection.version
        major_version += 1
        minor_version = 0
        statement = "UPDATE db_version SET db_version = ?, db_minor_version = ?"
        self._require_version_write(self.connection.action(statement, [major_version, minor_version]), statement)
        return self.connection.version

    def inc_minor_version(self):
        major_version, minor_version = self.connection.version
        minor_version += 1
        statement = "UPDATE db_version SET db_version = ?, db_minor_version = ?"
        self._require_version_write(self.connection.action(statement, [major_version, minor_version]), statement)
        return self.connection.version
