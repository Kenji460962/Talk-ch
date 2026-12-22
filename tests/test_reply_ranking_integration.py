import asyncio
from contextlib import asynccontextmanager
import sqlite3
import unittest

import aiosqlite
import local_archive
import reply_ranking as rank


class WriteLock:
    def __init__(self, db):
        self.db = db
        self.lock = asyncio.Lock()

    async def __aenter__(self):
        await self.lock.acquire()

    async def __aexit__(self, *exc):
        try:
            await self.db.rollback()
        finally:
            self.lock.release()


class ArchiveIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = await aiosqlite.connect(":memory:")
        self.db.row_factory = aiosqlite.Row
        self.addAsyncCleanup(self.db.close)
        await self.db.executescript("""
            CREATE TABLE threads(id INTEGER PRIMARY KEY, title TEXT, created_at TEXT);
            CREATE TABLE replies(id INTEGER PRIMARY KEY, thread_id INTEGER, poster_public_id TEXT,
                                 user_id TEXT, date TEXT, content TEXT);
            CREATE TABLE hidden_replies(reply_id INTEGER PRIMARY KEY);
            CREATE TABLE archived_threads_index(thread_id INTEGER PRIMARY KEY, title TEXT,
                                                reply_count INTEGER, archived_at TEXT);
            CREATE TABLE users(public_id TEXT PRIMARY KEY, username TEXT, icon_path TEXT);
            INSERT INTO threads VALUES (10,'old','2000-01-01 00:00:00');
            INSERT INTO replies VALUES
                (1,10,'a','a','2000-01-01 00:00:00','ok'),
                (2,10,'b','b','2000-01-01 00:00:00','hidden');
            INSERT INTO hidden_replies VALUES (2);
        """ + rank.SCHEMA)
        await self.db.commit()
        self.lock = WriteLock(self.db)

    async def archive(self, publisher):
        async def finish(awaitable):
            return await awaitable
        return await local_archive.archive_local(self.db, self.lock, finish, [], publisher=publisher)

    async def count(self, table):
        async with self.db.execute("SELECT count(*) FROM " + table) as cursor:
            return (await cursor.fetchone())[0]

    async def test_transfer_preserves_counts_and_hidden_exclusion(self):
        sql, params = rank.ranking_sql("all")
        async with self.db.execute(sql, params) as cursor:
            before = [(r["poster"], r["n"]) for r in await cursor.fetchall()]
        result = await self.archive(lambda root, tid, payload: payload["archived_at"])
        self.assertEqual(result["archived_count"], 1)
        async with self.db.execute(sql, params) as cursor:
            after = [(r["poster"], r["n"]) for r in await cursor.fetchall()]
        self.assertEqual(before, [("a", 1)])
        self.assertEqual(after, before)
        self.assertEqual(await self.count("reply_rank_archive"), 1)

    async def test_publish_failure_rolls_back_ledger_and_deletion(self):
        def fail(*args):
            raise OSError("disk full")
        result = await self.archive(fail)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(await self.count("replies"), 2)
        self.assertEqual(await self.count("reply_rank_archive"), 0)
        self.assertEqual(await self.count("reply_rank_sources"), 0)
        result = await self.archive(lambda root, tid, payload: payload["archived_at"])
        self.assertEqual(result["archived_count"], 1)
