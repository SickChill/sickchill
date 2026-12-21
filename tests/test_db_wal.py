"""SQLite WAL, cache size, and ANALYZE connection setup."""

import os
import unittest
from unittest.mock import patch

import sickchill.db as sickchill_db
from sickchill import db, settings
from sickchill.databases import cache


class DatabaseWalTests(unittest.TestCase):
    filename = "wal-settings.db"

    def setUp(self):
        self._wal = settings.DB_ENABLE_WAL
        self._cache = settings.DB_CACHE_SIZE
        settings.DB_ENABLE_WAL = False
        settings.DB_CACHE_SIZE = 8
        self._close()

    def tearDown(self):
        self._close()
        settings.DB_ENABLE_WAL = self._wal
        settings.DB_CACHE_SIZE = self._cache

    def _path(self):
        return db.db_full_path(os.path.join(os.path.dirname(__file__), self.filename))

    def _disconnect(self):
        path = self._path()
        connection = sickchill_db.db_cons.pop(path, None)
        if connection is not None:
            connection.close()
        sickchill_db.db_locks.pop(path, None)

    def _close(self):
        path = self._path()
        self._disconnect()
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = path + suffix
            if os.path.isfile(candidate):
                os.remove(candidate)

    def _open(self):
        return db.DBConnection(self.filename)

    def test_default_connection_keeps_delete_journal_and_sets_cache_size(self):
        connection = self._open()
        path = connection.full_path

        self.assertEqual(connection.select_one("PRAGMA journal_mode")[0], "delete")
        self.assertEqual(connection.select_one("PRAGMA cache_size")[0], -8192)
        connection.action("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER)")
        self.assertFalse(os.path.isfile(path + "-wal"))
        self.assertFalse(os.path.isfile(path + "-shm"))

    def test_enabled_wal_creates_sidecar_files(self):
        settings.DB_ENABLE_WAL = True
        settings.DB_CACHE_SIZE = 4
        connection = self._open()
        path = connection.full_path

        self.assertEqual(connection.select_one("PRAGMA journal_mode")[0], "wal")
        self.assertEqual(connection.select_one("PRAGMA cache_size")[0], -4096)
        self.assertTrue(os.path.isfile(path + "-wal"))
        self.assertTrue(os.path.isfile(path + "-shm"))

    def test_clearing_wal_restores_delete_journal(self):
        settings.DB_ENABLE_WAL = True
        connection = self._open()
        self.assertEqual(connection.select_one("PRAGMA journal_mode")[0], "wal")
        self._disconnect()

        settings.DB_ENABLE_WAL = False
        connection = self._open()
        self.assertEqual(connection.select_one("PRAGMA journal_mode")[0], "delete")
        self.assertFalse(os.path.isfile(connection.full_path + "-wal"))
        self.assertFalse(os.path.isfile(connection.full_path + "-shm"))

    def test_failed_db_stays_on_delete_journal_when_wal_is_enabled(self):
        settings.DB_ENABLE_WAL = True
        failed_name = os.path.join(os.path.dirname(__file__), "failed.db")
        failed_path = db.db_full_path(failed_name)
        existing = sickchill_db.db_cons.pop(failed_path, None)
        if existing is not None:
            existing.close()
        sickchill_db.db_locks.pop(failed_path, None)

        connection = db.DBConnection("failed.db")
        try:
            self.assertEqual(connection.select_one("PRAGMA journal_mode")[0], "delete")
            self.assertEqual(connection.select_one("PRAGMA cache_size")[0], -8192)
            self.assertFalse(os.path.isfile(connection.full_path + "-wal"))
            self.assertFalse(os.path.isfile(connection.full_path + "-shm"))
        finally:
            cached = sickchill_db.db_cons.pop(connection.filename, None)
            if cached is not None:
                cached.close()
            sickchill_db.db_locks.pop(connection.filename, None)

    def test_wal_failure_falls_back_to_delete_journal(self):
        settings.DB_ENABLE_WAL = True
        real_isfile = os.path.isfile

        def hide_wal_files(path):
            if str(path).endswith(("-wal", "-shm")):
                return False
            return real_isfile(path)

        with patch("sickchill.db.os.path.isfile", side_effect=hide_wal_files):
            connection = self._open()

        self.assertEqual(connection.select_one("PRAGMA journal_mode")[0], "delete")
        connection.action("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER)")
        self.assertEqual(connection.select_one("SELECT COUNT(*) FROM wal_probe")[0], 0)

    def test_schema_upgrade_runs_analyze(self):
        connection = self._open()
        db.upgrade_database(connection, cache.InitialSchema)

        tables = {row[0] for row in connection.select("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("sqlite_stat1", tables)

        connection.action("DROP TABLE sqlite_stat1")
        db.upgrade_database(connection, cache.InitialSchema)
        tables = {row[0] for row in connection.select("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertNotIn("sqlite_stat1", tables)


if __name__ == "__main__":
    unittest.main()
