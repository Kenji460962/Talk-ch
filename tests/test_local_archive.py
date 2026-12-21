import functools
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import local_archive


def synchronous(test):
    @functools.wraps(test)
    def run(self):
        async def immediate(fn, *args):
            return fn(*args)
        with patch.object(local_archive.asyncio, "to_thread", immediate):
            coroutine = test(self)
            try:
                coroutine.send(None)
            except StopIteration:
                return
            finally:
                coroutine.close()
        self.fail("unexpected asynchronous suspension")
    return run


class Cursor:
    def __init__(self, cursor):
        self.cursor = cursor

    async def fetchall(self):
        return self.cursor.fetchall()

    async def close(self):
        self.cursor.close()


class Connection:
    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row

    async def execute(self, sql, args=()):
        return Cursor(self.db.execute(sql, args))

    async def commit(self):
        self.db.commit()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.db.rollback()


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"TALKCH_ARCHIVE_DIR": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.conn = Connection()
        self.addCleanup(self.conn.db.close)
        self.conn.db.executescript("""
            CREATE TABLE threads(id INTEGER PRIMARY KEY, title TEXT, created_at TEXT);
            CREATE TABLE replies(id INTEGER PRIMARY KEY, thread_id INTEGER, date TEXT);
            CREATE TABLE archived_threads_index(thread_id INTEGER PRIMARY KEY, title TEXT,
                reply_count INTEGER, archived_at TEXT);
            INSERT INTO threads VALUES(10, 'old', '2000-01-01');
            INSERT INTO replies VALUES(1, 10, '2000-01-01');
        """)

    async def run_archive(self):
        async def finish(awaitable):
            return await awaitable
        return await local_archive.archive_local(self.conn, self.conn, finish, [])

    @synchronous
    async def test_success(self):
        with patch.object(local_archive, "publish", return_value="2020-01-01") as publish:
            result = await self.run_archive()
        self.assertEqual(result["archived_count"], 1)
        publish.assert_called_once()
        self.assertEqual(self.conn.db.execute("SELECT count(*) FROM threads").fetchone()[0], 0)
        self.assertEqual(self.conn.db.execute("SELECT count(*) FROM archived_threads_index").fetchone()[0], 1)

    @synchronous
    async def test_storage_failure_keeps_original(self):
        with patch.object(local_archive, "publish", side_effect=OSError("disk full")):
            result = await self.run_archive()
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(self.conn.db.execute("SELECT count(*) FROM replies").fetchone()[0], 1)
        self.assertEqual(self.conn.db.execute("SELECT count(*) FROM threads").fetchone()[0], 1)

    @synchronous
    async def test_recent_thread_kept(self):
        self.conn.db.execute("UPDATE replies SET date = '2999-01-01'")
        self.conn.db.commit()
        with patch.object(local_archive, "publish") as publish:
            result = await self.run_archive()
        self.assertEqual(result["archived_count"], 0)
        publish.assert_not_called()
