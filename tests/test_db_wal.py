"""SQLite WAL, cache size, and ANALYZE connection setup."""

import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from unittest.mock import patch

import sickchill.db as sickchill_db
from sickchill import db, settings
from sickchill.databases import cache
from sickchill.helper import helpers
from sickchill.update_manager.runner import UpdateManager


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
        sickchill_db.close_reader_connections()
        connection = sickchill_db.db_cons.pop(path, None)
        if connection is not None:
            connection.close()
        sickchill_db.db_locks.pop(path, None)
        sickchill_db.db_wal_active.pop(path, None)
        named = sickchill_db.db_cons.pop(self.filename, None)
        if named is not None:
            named.close()
        sickchill_db.db_locks.pop(self.filename, None)
        sickchill_db.db_wal_active.pop(self.filename, None)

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
        # wal-settings.db is not a main database → SQLite default cache
        self.assertEqual(connection.select_one("PRAGMA cache_size")[0], -2000)
        connection.action("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER)")
        self.assertFalse(os.path.isfile(path + "-wal"))
        self.assertFalse(os.path.isfile(path + "-shm"))

    def test_enabled_wal_creates_sidecar_files(self):
        settings.DB_ENABLE_WAL = True
        settings.DB_CACHE_SIZE = 4
        connection = self._open()
        path = connection.full_path

        self.assertEqual(connection.select_one("PRAGMA journal_mode")[0], "wal")
        # wal-settings.db is not a main database → SQLite default cache
        self.assertEqual(connection.select_one("PRAGMA cache_size")[0], -2000)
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
            # failed.db is excluded from both WAL and the large cache
            self.assertEqual(connection.select_one("PRAGMA cache_size")[0], -2000)
            self.assertFalse(os.path.isfile(connection.full_path + "-wal"))
            self.assertFalse(os.path.isfile(connection.full_path + "-shm"))
        finally:
            cached = sickchill_db.db_cons.pop(connection.filename, None)
            if cached is not None:
                cached.close()
            sickchill_db.db_locks.pop(connection.filename, None)

    def test_main_databases_receive_configured_cache_size(self):
        """sickchill.db and movies.db receive the user-configured cache; others do not."""
        settings.DB_CACHE_SIZE = 8
        for name in ("sickchill.db", "movies.db"):
            with self.subTest(name=name):
                path = db.db_full_path(name)
                existing = sickchill_db.db_cons.pop(path, None)
                if existing is not None:
                    existing.close()
                sickchill_db.db_locks.pop(path, None)

                connection = db.DBConnection(name)
                try:
                    self.assertEqual(connection.select_one("PRAGMA cache_size")[0], -8192)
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

    def _wal_database_with_uncheckpointed_commit(self, path):
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE db_version (db_version INTEGER, db_minor_version INTEGER)")
        connection.execute("INSERT INTO db_version VALUES (44, 8)")
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("UPDATE db_version SET db_minor_version = 9")
        connection.commit()
        return connection

    def test_sqlite_backup_includes_uncheckpointed_wal_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "wal-backup.db")
            live = self._wal_database_with_uncheckpointed_commit(path)
            try:
                copied = os.path.join(tmp, "copied.db")
                snapshot = os.path.join(tmp, "snapshot.db")
                shutil.copy(path, copied)
                db.backup_sqlite_database(path, snapshot)

                copied_con = sqlite3.connect(copied)
                snapshot_con = sqlite3.connect(snapshot)
                try:
                    self.assertEqual(copied_con.execute("SELECT db_minor_version FROM db_version").fetchone()[0], 8)
                    self.assertEqual(snapshot_con.execute("SELECT db_minor_version FROM db_version").fetchone()[0], 9)
                    self.assertEqual(db.sqlite_database_version_label(snapshot), "44.9")
                finally:
                    copied_con.close()
                    snapshot_con.close()
            finally:
                live.close()

    def test_versioned_database_backup_captures_wal_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sickchill.db")
            live = self._wal_database_with_uncheckpointed_commit(path)
            try:
                self.assertTrue(helpers.backupVersionedFile(path, "44.9"))
                backup_path = path + ".v44.9"
                self.assertEqual(db.sqlite_database_version_label(backup_path), "44.9")
            finally:
                live.close()

    def test_backup_to_dir_archives_wal_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = os.path.join(tmp, "data")
            backup_dir = os.path.join(tmp, "backup")
            cache_dir = os.path.join(data_dir, "cache")
            os.mkdir(data_dir)
            os.mkdir(backup_dir)
            os.mkdir(cache_dir)
            config_file = os.path.join(data_dir, "config.ini")
            with open(config_file, "w", encoding="utf-8") as handle:
                handle.write("[General]\n")

            live_connections = []
            try:
                for name in ("sickchill.db", "failed.db", "cache.db"):
                    live_connections.append(self._wal_database_with_uncheckpointed_commit(os.path.join(data_dir, name)))

                with (
                    patch.object(settings, "DATA_DIR", data_dir),
                    patch.object(settings, "CONFIG_FILE", config_file),
                    patch.object(settings, "CACHE_DIR", cache_dir),
                ):
                    archive = UpdateManager.backup_to_dir(backup_dir)

                self.assertTrue(archive)
                extract_dir = os.path.join(tmp, "extract")
                os.mkdir(extract_dir)
                with zipfile.ZipFile(archive) as zipped:
                    zipped.extract("sickchill.db", extract_dir)
                self.assertEqual(db.sqlite_database_version_label(os.path.join(extract_dir, "sickchill.db")), "44.9")
            finally:
                for connection in live_connections:
                    connection.close()

    def test_restore_moves_wal_sidecars_with_the_old_database(self):
        from SickChill import SickChill

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "restore")
            dst_dir = os.path.join(tmp, "data")
            os.mkdir(src_dir)
            os.mkdir(dst_dir)
            restored = os.path.join(src_dir, "sickchill.db")
            current = os.path.join(dst_dir, "sickchill.db")
            with open(restored, "wb") as handle:
                handle.write(b"restored")
            with open(current, "wb") as handle:
                handle.write(b"current")
            with open(current + "-wal", "wb") as handle:
                handle.write(b"wal")
            with open(current + "-shm", "wb") as handle:
                handle.write(b"shm")

            self.assertTrue(SickChill.restore_db(src_dir, dst_dir))
            self.assertFalse(os.path.isfile(current + "-wal"))
            self.assertFalse(os.path.isfile(current + "-shm"))
            with open(current, "rb") as handle:
                self.assertEqual(handle.read(), b"restored")
            backups = [name for name in os.listdir(dst_dir) if name.startswith("sickchill.db.bak-")]
            self.assertTrue(any(name.endswith("-wal") for name in backups))
            self.assertTrue(any(name.endswith("-shm") for name in backups))

    def test_restore_keeps_live_database_when_sidecar_retirement_fails(self):
        from SickChill import SickChill

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "restore")
            dst_dir = os.path.join(tmp, "data")
            os.mkdir(src_dir)
            os.mkdir(dst_dir)
            restored = os.path.join(src_dir, "sickchill.db")
            current = os.path.join(dst_dir, "sickchill.db")
            with open(restored, "wb") as handle:
                handle.write(b"restored")
            with open(current, "wb") as handle:
                handle.write(b"current")
            with open(current + "-wal", "wb") as handle:
                handle.write(b"wal")

            real_move = shutil.move

            def fail_wal_move(source, destination):
                if str(source).endswith("-wal"):
                    raise OSError("sidecar locked")
                return real_move(source, destination)

            with patch("SickChill.shutil.move", side_effect=fail_wal_move):
                self.assertFalse(SickChill.restore_db(src_dir, dst_dir))

            with open(current, "rb") as handle:
                self.assertEqual(handle.read(), b"current")
            self.assertTrue(os.path.isfile(current + "-wal"))
            self.assertTrue(os.path.isfile(restored))

    def test_restore_rolls_back_after_partial_destination_write(self):
        from SickChill import SickChill

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "restore")
            dst_dir = os.path.join(tmp, "data")
            os.mkdir(src_dir)
            os.mkdir(dst_dir)
            restored = os.path.join(src_dir, "sickchill.db")
            current = os.path.join(dst_dir, "sickchill.db")
            with open(restored, "wb") as handle:
                handle.write(b"restored")
            with open(current, "wb") as handle:
                handle.write(b"current")
            with open(current + "-wal", "wb") as handle:
                handle.write(b"wal")
            with open(current + "-shm", "wb") as handle:
                handle.write(b"shm")

            real_move = shutil.move

            def partial_install(source, destination):
                if os.path.normpath(str(source)) == os.path.normpath(restored):
                    with open(destination, "wb") as handle:
                        handle.write(b"partial")
                    raise OSError("install interrupted")
                return real_move(source, destination)

            with patch("SickChill.shutil.move", side_effect=partial_install):
                self.assertFalse(SickChill.restore_db(src_dir, dst_dir))

            with open(current, "rb") as handle:
                self.assertEqual(handle.read(), b"current")
            with open(current + "-wal", "rb") as handle:
                self.assertEqual(handle.read(), b"wal")
            with open(current + "-shm", "rb") as handle:
                self.assertEqual(handle.read(), b"shm")
            self.assertTrue(os.path.isfile(restored))

    def test_put_back_continues_after_one_retired_file_fails(self):
        from SickChill import SickChill

        with tempfile.TemporaryDirectory() as tmp:
            live_db = os.path.join(tmp, "sickchill.db")
            live_wal = live_db + "-wal"
            retired_db = os.path.join(tmp, "sickchill.db.bak")
            retired_wal = retired_db + "-wal"
            with open(retired_db, "wb") as handle:
                handle.write(b"current")
            with open(retired_wal, "wb") as handle:
                handle.write(b"wal")
            with open(live_db, "wb") as handle:
                handle.write(b"partial")

            real_remove = os.remove

            def fail_db_remove(path):
                if os.path.normpath(str(path)) == os.path.normpath(live_db):
                    raise OSError("live database locked")
                return real_remove(path)

            with patch("SickChill.os.remove", side_effect=fail_db_remove), self.assertRaises(OSError):
                SickChill._put_back_retired_files([(retired_db, live_db), (retired_wal, live_wal)])

            with open(live_wal, "rb") as handle:
                self.assertEqual(handle.read(), b"wal")
            self.assertTrue(os.path.isfile(retired_db))

    def test_restore_rolls_back_earlier_files_when_a_later_install_fails(self):
        from SickChill import SickChill

        with tempfile.TemporaryDirectory() as tmp:
            src_dir = os.path.join(tmp, "restore")
            dst_dir = os.path.join(tmp, "data")
            os.mkdir(src_dir)
            os.mkdir(dst_dir)
            restored_db = os.path.join(src_dir, "sickchill.db")
            restored_config = os.path.join(src_dir, "config.ini")
            current_db = os.path.join(dst_dir, "sickchill.db")
            current_config = os.path.join(dst_dir, "config.ini")
            with open(restored_db, "wb") as handle:
                handle.write(b"restored-db")
            with open(restored_config, "wb") as handle:
                handle.write(b"restored-config")
            with open(current_db, "wb") as handle:
                handle.write(b"current-db")
            with open(current_config, "wb") as handle:
                handle.write(b"current-config")

            real_move = shutil.move

            def fail_config_install(source, destination):
                if os.path.normpath(str(source)) == os.path.normpath(restored_config):
                    raise OSError("config install failed")
                return real_move(source, destination)

            with patch("SickChill.shutil.move", side_effect=fail_config_install), patch("sys.stderr") as stderr:
                self.assertFalse(SickChill.restore_db(src_dir, dst_dir))
            logged = "".join(call.args[0] for call in stderr.write.call_args_list)
            self.assertIn("failed while restoring config.ini", logged)
            self.assertIn("config install failed", logged)

            with open(current_db, "rb") as handle:
                self.assertEqual(handle.read(), b"current-db")
            with open(current_config, "rb") as handle:
                self.assertEqual(handle.read(), b"current-config")

            with open(restored_db, "wb") as handle:
                handle.write(b"restored-db")
            with open(restored_config, "wb") as handle:
                handle.write(b"restored-config")
            self.assertTrue(SickChill.restore_db(src_dir, dst_dir))
            with open(current_db, "rb") as handle:
                self.assertEqual(handle.read(), b"restored-db")
            with open(current_config, "rb") as handle:
                self.assertEqual(handle.read(), b"restored-config")

    def test_unreadable_existing_versioned_backup_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sickchill.db")
            live = self._wal_database_with_uncheckpointed_commit(path)
            backup_path = path + ".v44.9"
            try:
                self.assertTrue(helpers.backupVersionedFile(path, "44.9"))
                with open(backup_path, "rb") as handle:
                    original = handle.read()

                real_label = db.sqlite_database_version_label

                def fail_existing(candidate):
                    if os.path.normpath(os.fspath(candidate)) == os.path.normpath(backup_path):
                        raise sqlite3.DatabaseError("unreadable")
                    return real_label(candidate)

                with patch("sickchill.helper.helpers.db.sqlite_database_version_label", side_effect=fail_existing):
                    self.assertFalse(helpers.backupVersionedFile(path, "44.9"))

                self.assertTrue(os.path.isfile(backup_path))
                with open(backup_path, "rb") as handle:
                    self.assertEqual(handle.read(), original)
            finally:
                live.close()

    def test_versioned_backup_fails_when_snapshot_version_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "sickchill.db")
            live = self._wal_database_with_uncheckpointed_commit(path)
            try:
                with (
                    patch("sickchill.helper.helpers.db.sqlite_database_version_label", side_effect=sqlite3.DatabaseError("unreadable")),
                    patch("sickchill.helper.helpers.time.sleep"),
                ):
                    self.assertFalse(helpers.backupVersionedFile(path, "44.9"))
                self.assertFalse(os.path.isfile(path + ".v44.9"))
            finally:
                live.close()

    def test_select_does_not_commit(self):
        connection = self._open()
        connection.action("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER)")
        connection.action("INSERT INTO wal_probe VALUES (1)")

        traced = []
        connection.connection.set_trace_callback(traced.append)
        try:
            rows = connection.select("SELECT id FROM wal_probe")
        finally:
            connection.connection.set_trace_callback(None)

        self.assertEqual([row[0] for row in rows], [1])
        self.assertFalse(any(statement.strip().upper() == "COMMIT" for statement in traced))

    def test_wal_reader_sees_committed_writes_from_another_thread(self):
        settings.DB_ENABLE_WAL = True
        connection = self._open()
        connection.action("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER)")
        connection.action("INSERT INTO wal_probe VALUES (7)")

        seen = []

        def read_from_thread():
            seen.append([row[0] for row in db.DBConnection(self.filename).select("SELECT id FROM wal_probe")])

        worker = threading.Thread(target=read_from_thread)
        worker.start()
        worker.join()

        self.assertEqual(seen, [[7]])
        self.assertTrue(sickchill_db.db_wal_active.get(connection.filename) or sickchill_db._reader_connections)

    def test_finished_worker_readers_are_released(self):
        settings.DB_ENABLE_WAL = True
        connection = self._open()
        connection.action("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER)")
        connection.action("INSERT INTO wal_probe VALUES (3)")

        def read_from_thread():
            db.DBConnection(self.filename).select("SELECT id FROM wal_probe")

        for _ in range(3):
            worker = threading.Thread(target=read_from_thread)
            worker.start()
            worker.join()
            connection.select("SELECT id FROM wal_probe")

        readers = sickchill_db._reader_connections.get(connection.filename) or []
        self.assertEqual(len(readers), 1)

    def test_stop_database_connections_closes_wal_readers(self):
        from SickChill import SickChill

        settings.DB_ENABLE_WAL = True
        connection = self._open()
        connection.action("CREATE TABLE IF NOT EXISTS wal_probe (id INTEGER)")
        connection.select("SELECT id FROM wal_probe")
        self.assertTrue(sickchill_db._reader_connections.get(connection.filename))

        held_cons = {name: handle for name, handle in sickchill_db.db_cons.items() if name != connection.filename}
        held_locks = {name: lock for name, lock in sickchill_db.db_locks.items() if name != connection.filename}
        held_wal = {name: active for name, active in sickchill_db.db_wal_active.items() if name != connection.filename}
        for name in held_cons:
            sickchill_db.db_cons.pop(name, None)
            sickchill_db.db_locks.pop(name, None)
            sickchill_db.db_wal_active.pop(name, None)
        try:
            SickChill.stop_database_connections()
            self.assertFalse(sickchill_db.db_cons)
            self.assertFalse(any(sickchill_db._reader_connections.values()))
        finally:
            sickchill_db.db_cons.update(held_cons)
            sickchill_db.db_locks.update(held_locks)
            sickchill_db.db_wal_active.update(held_wal)

        moved = connection.full_path + ".moved"
        os.replace(connection.full_path, moved)
        os.replace(moved, connection.full_path)

    def test_delete_journal_setup_reports_when_wal_cannot_be_cleared(self):
        settings.DB_ENABLE_WAL = False
        connection = self._open()
        self._disconnect()

        raw = sqlite3.connect(connection.full_path)
        try:
            with (
                patch("sickchill.db._journal_mode", return_value="wal"),
                self.assertLogs("sickchill", level="WARNING") as captured,
            ):
                db.configure_sqlite_connection(raw, connection.full_path, self.filename)
            self.assertTrue(any("after requesting DELETE" in message for message in captured.output))
        finally:
            raw.close()


if __name__ == "__main__":
    unittest.main()
