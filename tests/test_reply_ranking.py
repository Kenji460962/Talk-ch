import sqlite3
import unittest
from datetime import datetime, timezone
from importlib.util import spec_from_file_location, module_from_spec
from pathlib import Path
import sys
import tempfile
import json
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import reply_ranking as rank
from reply_ranking import initialize, import_payload, missing_sources


class AsyncCursor:
    def __init__(self, cursor):
        self.cursor = cursor
    async def fetchall(self):
        return self.cursor.fetchall()
    async def fetchone(self):
        return self.cursor.fetchone()
    async def close(self):
        self.cursor.close()


class AsyncDB:
    def __init__(self, db):
        self.db = db
    async def execute(self, sql, args=()):
        return AsyncCursor(self.db.execute(sql, args))
    async def executemany(self, sql, args):
        return AsyncCursor(self.db.executemany(sql, args))
    async def commit(self):
        self.db.commit()
    async def rollback(self):
        self.db.rollback()


def immediate(coro):
    # The adapter above completes synchronously without an event loop.
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    finally:
        coro.close()
    raise AssertionError("unexpected suspension")


class RankingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE replies(id INTEGER PRIMARY KEY, thread_id INTEGER, poster_public_id TEXT,
              user_id TEXT, date TEXT, content TEXT);
            CREATE TABLE hidden_replies(reply_id INTEGER PRIMARY KEY);
            CREATE TABLE users(public_id TEXT PRIMARY KEY, username TEXT, icon_path TEXT);
            CREATE TABLE archived_threads_index(thread_id INTEGER PRIMARY KEY, reply_count INTEGER);
            INSERT INTO users VALUES ('a','Alice',''),('b','Bob',''),('c','Carol','');
            INSERT INTO replies VALUES
            (1,10,'a','a','2026-12-20 15:00:00','ok'),
            (2,10,'a','a','2026-12-21 00:00:00','ok'),
            (3,10,'b','b','2026-12-21 00:00:00','ok'),
            (4,10,'c','c','2026-12-21 00:00:00','ok'),
            (5,10,NULL,'anon','2026-12-21 00:00:00','ok'),
            (6,10,'a','???','2026-12-21 00:00:00','hidden'),
            (7,10,'a','a','2026-12-21 00:00:00','内容を送信取り消しされました。'),
            (8,10,'a','a','bad','ok'),
            (9,10,'a','a','2026-12-21 00:00:00','ok');
            INSERT INTO hidden_replies VALUES (9);
            INSERT INTO archived_threads_index VALUES (20, 1);
        """)
        initialize(self.db)

    def rows(self, period="all", now=None):
        sql, args = rank.ranking_sql(period, now or datetime(2026, 12, 21, tzinfo=timezone.utc))
        return [dict(r) for r in self.db.execute(sql, args)]

    def test_rank_and_exclusions(self):
        rows = self.rows()
        self.assertEqual([(r["poster"], r["n"], r["position"]) for r in rows],
                         [("a", 2, 1), ("b", 1, 2), ("c", 1, 2)])
        self.db.execute("INSERT INTO replies VALUES (11,10,'d','d','2026-12-21 00:00:00','ok')")
        self.assertEqual(self.rows()[-1]["position"], 2)

    def test_profile_lifetime_ranking_matches_profile_count_and_ties(self):
        sql, args = rank.profile_lifetime_sql()
        rows = [dict(r) for r in self.db.execute(sql, args)]
        by_poster = {r["poster"]: r for r in rows}
        profile_count = self.db.execute(
            "SELECT COUNT(*) FROM replies WHERE poster_public_id = ?", ("a",)
        ).fetchone()[0]
        self.assertEqual(by_poster["a"]["n"], profile_count)
        self.assertEqual(by_poster["a"]["position"], 1)
        self.assertEqual(by_poster["b"]["position"], 2)
        self.assertEqual(by_poster["c"]["position"], 2)
        self.assertEqual(len(rows), 3)

        sql, args = rank.profile_lifetime_sql("c")
        rows = [dict(r) for r in self.db.execute(sql, args)]
        self.assertIn("c", {r["poster"] for r in rows})

    def test_profile_lifetime_query_runner_passes_sql_and_params_separately(self):
        calls = []
        async def query(sql, args=()):
            calls.append((sql, args))
            return []

        result = immediate(rank.fetch_profile_lifetime_rows(query, "member-1"))
        expected_sql, expected_args = rank.profile_lifetime_sql("member-1")
        self.assertEqual(result, [])
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0][0], str)
        self.assertEqual(calls[0], (expected_sql, expected_args))

    def test_profile_lifetime_limit_and_member_outside_top_100(self):
        self.db.executemany("INSERT INTO replies VALUES (?, 10, ?, ?, '2026-12-21 00:00:00', 'ok')",
                            [(100 + i, f"user{i:03}", f"user{i:03}") for i in range(120)])
        sql, args = rank.profile_lifetime_sql()
        rows = [dict(r) for r in self.db.execute(sql, args)]
        self.assertEqual(len(rows), 100)

        sql, args = rank.profile_lifetime_sql("user119")
        rows = [dict(r) for r in self.db.execute(sql, args)]
        self.assertEqual(len(rows), 101)
        own = next(r for r in rows if r["poster"] == "user119")
        self.assertEqual(own["position"], 2)

    def test_jst_boundaries(self):
        now = datetime(2026, 12, 20, 15, tzinfo=timezone.utc)
        start, end = rank.bounds("week", now)
        self.assertEqual(start, int(now.timestamp()))
        self.assertEqual(end - start, 7 * 86400)
        start, end = rank.bounds("month", datetime(2026, 12, 31, 15, tzinfo=timezone.utc))
        self.assertEqual(start, int(datetime(2026, 12, 31, 15, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(end - start, 31 * 86400)
        self.assertEqual(sum(r["n"] for r in self.rows("week")), 3)
        self.db.execute("INSERT INTO replies VALUES (30,10,'edge','edge','2026-12-20T14:59:59Z','ok')")
        self.assertEqual(sum(r["n"] for r in self.rows("week")), 3)
        self.db.execute("INSERT INTO replies VALUES (31,10,'edge','edge','2026-12-20T15:00:00Z','ok')")
        self.assertEqual(sum(r["n"] for r in self.rows("week")), 4)
        self.db.execute("INSERT INTO replies VALUES (32,10,'edge','edge','2026-12-21 00:00:00+09:00','ok')")
        self.assertEqual(sum(r["n"] for r in self.rows("week")), 5)
        month_start = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
        self.db.execute("INSERT INTO replies VALUES (33,10,'before','before','2026-11-30T14:59:59Z','ok')")
        self.assertEqual(sum(r["n"] for r in self.rows("month", month_start)), 7)
        self.db.execute("INSERT INTO replies VALUES (34,10,'atstart','atstart','2026-11-30T15:00:00Z','ok')")
        self.assertEqual(sum(r["n"] for r in self.rows("month", month_start)), 8)

    def test_import_retry_and_banned(self):
        payload = {"thread": {"id": 20}, "replies": [
            {"id": 20, "thread_id": 20, "poster_public_id": "banned", "user_id": "banned",
             "date": "2026-12-21T00:00:00Z", "content": "ok"}]}
        self.assertEqual(import_payload(self.db, 20, payload), 0)
        first = self.rows()
        import_payload(self.db, 20, payload)
        self.assertEqual(first, self.rows())
        with tempfile.TemporaryDirectory() as root:
            Path(root, "thread_20.json").write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(missing_sources(self.db, [root]), [])
        self.assertIn("退会済みユーザー", [rank.public_row(r)["username"] for r in first])
        broken = {"thread": {"id": 20}, "replies": [{"id": 20, "thread_id": 99}]}
        with self.assertRaises(ValueError):
            import_payload(self.db, 20, broken)
        self.assertEqual(first, self.rows())

    def test_archive_move_and_live_precedence(self):
        before = self.rows()
        replies = [dict(r) for r in self.db.execute("SELECT * FROM replies WHERE thread_id=10")]
        # Hidden rows in the live schema are already masked by the moderation path.
        immediate(rank.record_source(AsyncDB(self.db), 10, replies))
        self.assertEqual(before, self.rows())
        self.db.execute("DELETE FROM replies WHERE thread_id=10")
        self.assertEqual(before, self.rows())

    def test_moderation_changes(self):
        self.db.execute("INSERT INTO hidden_replies VALUES (2)")
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 1)
        self.db.execute("DELETE FROM hidden_replies WHERE reply_id=2")
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 2)
        self.db.execute("UPDATE replies SET user_id='???' WHERE id=2")
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 1)
        self.db.execute("UPDATE replies SET user_id='a' WHERE id=2")
        self.db.execute("UPDATE replies SET content='内容を送信取り消しされました。' WHERE id=2")
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 1)
        self.db.execute("DELETE FROM replies WHERE id=2")
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 1)

    def test_invalid_dates_and_anonymous(self):
        self.assertIsNone(rank.archive_row({"id": 99, "poster_public_id": "a", "user_id": "a", "date": "bad"}))
        self.assertIsNone(rank.archive_row({"id": 99, "user_id": "a", "date": "2026-12-21 00:00:00"}))
        row = rank.archive_row({"id": 99, "poster_public_id": "a", "user_id": "a",
                                "date": "2026-12-21 00:00:00"})
        self.assertEqual(row[2], int(datetime(2026, 12, 20, 15, tzinfo=timezone.utc).timestamp()))

    def test_unmarked_archive_rows_are_excluded(self):
        stamp = int(datetime(2026, 12, 20, 15, tzinfo=timezone.utc).timestamp())
        self.db.execute("INSERT INTO reply_rank_archive VALUES (20,20,'banned',?)", (stamp,))
        self.db.execute("INSERT INTO reply_rank_sources VALUES (20,1)")
        self.assertNotIn("banned", [r["poster"] for r in self.rows()])
        self.db.execute("INSERT INTO reply_rank_local_sources VALUES (20,1)")
        self.assertIn("banned", [r["poster"] for r in self.rows()])

    def test_archived_hidden_reply_is_removed_and_restored(self):
        payload = {"thread": {"id": 20}, "replies": [
            {"id": 21, "thread_id": 20, "poster_public_id": "a", "user_id": "a",
             "date": "2026-12-21 00:00:00", "content": "ok"}]}
        import_payload(self.db, 20, payload)
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 3)
        self.db.execute("INSERT INTO hidden_replies VALUES (21)")
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 2)
        self.db.execute("DELETE FROM hidden_replies WHERE reply_id=21")
        self.assertEqual(next(r["n"] for r in self.rows() if r["poster"] == "a"), 3)

    def test_rank_module_does_not_offer_remote_archive_import(self):
        source = Path(rank.__file__).read_text(encoding="utf-8")
        self.assertNotIn("--r2", source.lower())
        self.assertNotIn("R2_ENDPOINT", source)
        self.assertNotIn("import boto3", source)

    def test_period_query_uses_live_and_archive_time_indexes(self):
        sql, params = rank.ranking_sql("week")
        details = [row[3] for row in self.db.execute("EXPLAIN QUERY PLAN " + sql, params)]
        self.assertTrue(any("idx_replies_rank_time" in detail for detail in details), details)
        self.assertTrue(any("idx_reply_rank_archive_time" in detail for detail in details), details)

    def test_old_archive_ledger_starts_unready_after_local_only_migration(self):
        old = sqlite3.connect(":memory:")
        try:
            old.executescript("""
                CREATE TABLE replies(id INTEGER PRIMARY KEY, thread_id INTEGER, poster_public_id TEXT,
                    user_id TEXT, date TEXT, content TEXT);
                CREATE TABLE reply_rank_archive(reply_id INTEGER PRIMARY KEY, thread_id INTEGER,
                    poster_public_id TEXT, posted_at INTEGER);
                CREATE TABLE reply_rank_state(name TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT INTO reply_rank_state VALUES ('ready','1');
            """)
            initialize(old)
            self.assertEqual(old.execute("SELECT value FROM reply_rank_state WHERE name='ready'").fetchone()[0], "0")
        finally:
            old.close()

    def test_local_cli_import_and_readiness_check_use_test_database_only(self):
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root, "ranking-test.sqlite3")
            archive_dir = Path(root, "archives")
            archive_dir.mkdir()
            db = sqlite3.connect(db_path)
            db.executescript("""
                CREATE TABLE replies(id INTEGER PRIMARY KEY, thread_id INTEGER, poster_public_id TEXT,
                    user_id TEXT, date TEXT, content TEXT);
                CREATE TABLE hidden_replies(reply_id INTEGER PRIMARY KEY);
                CREATE TABLE archived_threads_index(thread_id INTEGER PRIMARY KEY, reply_count INTEGER);
                INSERT INTO archived_threads_index VALUES (20,1);
            """)
            db.commit()
            db.close()
            payload = {"thread": {"id": 20}, "replies": [
                {"id": 20, "thread_id": 20, "poster_public_id": "a", "user_id": "a",
                 "date": "2026-12-21 00:00:00", "content": "ok"}]}
            Path(archive_dir, "thread_20.json").write_text(json.dumps(payload), encoding="utf-8")
            commands = [
                ["reply_ranking", "--db", str(db_path), "init"],
                ["reply_ranking", "--db", str(db_path), "import", "--local", str(archive_dir)],
                ["reply_ranking", "--db", str(db_path), "import", "--local", str(archive_dir)],
                ["reply_ranking", "--db", str(db_path), "check", "--local", str(archive_dir)],
                ["reply_ranking", "--db", str(db_path), "mark-ready", "--local", str(archive_dir)],
            ]
            for command in commands:
                with patch("sys.argv", command):
                    rank.main()
            db = sqlite3.connect(db_path)
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM reply_rank_archive").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT value FROM reply_rank_state WHERE name='ready'").fetchone()[0], "1")
            finally:
                db.close()

    def test_bad_archive_file_does_not_block_others_and_can_be_retried(self):
        with tempfile.TemporaryDirectory() as root:
            db_path = Path(root, "ranking-test.sqlite3")
            archive_dir = Path(root, "archives")
            archive_dir.mkdir()
            db = sqlite3.connect(db_path)
            db.executescript("""
                CREATE TABLE replies(id INTEGER PRIMARY KEY, thread_id INTEGER, poster_public_id TEXT,
                    user_id TEXT, date TEXT, content TEXT);
                CREATE TABLE hidden_replies(reply_id INTEGER PRIMARY KEY);
                CREATE TABLE archived_threads_index(thread_id INTEGER PRIMARY KEY, reply_count INTEGER);
                INSERT INTO archived_threads_index VALUES (30,1), (31,1);
            """)
            initialize(db)
            db.close()
            good = {"thread": {"id": 30}, "replies": [
                {"id": 30, "thread_id": 30, "poster_public_id": "a", "user_id": "a",
                 "date": "2026-12-21 00:00:00", "content": "ok"}]}
            repaired = {"thread": {"id": 31}, "replies": [
                {"id": 31, "thread_id": 31, "poster_public_id": "b", "user_id": "b",
                 "date": "2026-12-21 00:00:00", "content": "ok"}]}
            Path(archive_dir, "thread_30.json").write_text(json.dumps(good), encoding="utf-8")
            bad_path = Path(archive_dir, "thread_31.json")
            bad_path.write_text("{broken json", encoding="utf-8")
            command = ["reply_ranking", "--db", str(db_path), "import", "--local", str(archive_dir)]
            with patch("sys.argv", command):
                self.assertEqual(rank.main(), 1)
            db = sqlite3.connect(db_path)
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM reply_rank_archive").fetchone()[0], 1)
                self.assertEqual(rank.missing_sources(db, [str(archive_dir)]), [31])
            finally:
                db.close()
            bad_path.write_text(json.dumps(repaired), encoding="utf-8")
            with patch("sys.argv", command):
                self.assertEqual(rank.main(), 0)
            db = sqlite3.connect(db_path)
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM reply_rank_archive").fetchone()[0], 2)
                self.assertEqual(rank.missing_sources(db, [str(archive_dir)]), [])
            finally:
                db.close()

    def test_missing_local_file_is_reported_but_legacy_remote_index_is_excluded(self):
        with tempfile.TemporaryDirectory() as root:
            archive_dir = Path(root, "archives")
            archive_dir.mkdir()
            db = sqlite3.connect(":memory:")
            db.executescript("""
                CREATE TABLE archived_threads_index(thread_id INTEGER PRIMARY KEY, reply_count INTEGER);
                INSERT INTO archived_threads_index VALUES (99, 3), (100, 4);
                CREATE TABLE reply_rank_local_sources(thread_id INTEGER PRIMARY KEY, reply_count INTEGER);
                INSERT INTO reply_rank_local_sources VALUES (99, 3);
            """)
            self.assertEqual(rank.missing_sources(db, [str(archive_dir)]), [99])
            db.close()

    def test_rankings_are_in_left_navigation_and_own_screen(self):
        index = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-tab="rankings-tab"', index)
        self.assertIn('id="rankings-tab" class="content-section"', index)
        self.assertIn('data-ranking-mode="games"', index)
        self.assertIn('data-ranking-mode="replies"', index)
        self.assertNotIn('data-period=', index)
        rank_script = index[index.rfind("<script>"):index.rfind("</script>")]
        self.assertIn("text.textContent = name", rank_script)
        self.assertNotIn("location.reload", rank_script)
        self.assertIn("@media (max-width: 600px)", index)
        app = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("@app.get('/api/game-rankings')", app)
        self.assertIn("@app.get('/rankings')", app)
        self.assertIn("fetch_profile_lifetime_rows", app)

    def test_api_limit_and_own_rank(self):
        self.db.executemany("INSERT INTO replies VALUES (?, 10, ?, ?, '2026-12-21 00:00:00', 'ok')",
                            [(100 + i, f"user{i:03}", f"user{i:03}") for i in range(120)])
        self.db.execute("INSERT INTO users VALUES ('user119','Ranked user','/static/avatar.png')")
        async def query(sql, args=()):
            return [dict(r) for r in self.db.execute(sql, args)]
        with self.assertRaises(RuntimeError):
            immediate(rank.get_ranking(query, "all", "user119"))
        self.db.execute("UPDATE reply_rank_state SET value='1' WHERE name='ready'")
        result = immediate(rank.get_ranking(query, "all", "user119"))
        self.assertEqual(len(result["items"]), 100)
        self.assertIsNotNone(result["me"])
        self.assertEqual(result["me"]["rank"], 2)
        self.assertEqual(result["me"]["profile_url"], "/profile/user119")

    def test_conflicting_archive_is_rejected(self):
        payload = {"thread": {"id": 20}, "replies": [
            {"id": 20, "thread_id": 20, "poster_public_id": "a", "user_id": "a",
             "date": "2026-12-21 00:00:00"}]}
        import_payload(self.db, 20, payload)
        payload["replies"][0]["poster_public_id"] = "b"
        with self.assertRaises(ValueError):
            import_payload(self.db, 20, payload)
        self.assertEqual(self.db.execute("SELECT poster_public_id FROM reply_rank_archive").fetchone()[0], "a")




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
        with tempfile.TemporaryDirectory() as root:
            with patch.dict("os.environ", {"TALKCH_ARCHIVE_DIR": root}), \
                    patch.object(local_archive, "publish", publisher):
                return await local_archive.archive_local(self.db, self.lock, finish, [])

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
        self.assertEqual(await self.count("reply_rank_local_sources"), 1)

    async def test_publish_failure_rolls_back_ledger_and_deletion(self):
        def fail(*args):
            raise OSError("disk full")
        result = await self.archive(fail)
        self.assertEqual(len(result["errors"]), 1)
        self.assertEqual(await self.count("replies"), 2)
        self.assertEqual(await self.count("reply_rank_archive"), 0)
        self.assertEqual(await self.count("reply_rank_sources"), 0)
        self.assertEqual(await self.count("reply_rank_local_sources"), 0)
        result = await self.archive(lambda root, tid, payload: payload["archived_at"])
        self.assertEqual(result["archived_count"], 1)


if __name__ == "__main__":
    unittest.main()
