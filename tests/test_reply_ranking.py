import sqlite3
import unittest
from datetime import datetime, timezone
from importlib.util import spec_from_file_location, module_from_spec
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import reply_ranking as rank
from import_reply_ranking import initialize, import_payload, missing_sources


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

    def rows(self, period="all"):
        sql, args = rank.ranking_sql(period, datetime(2026, 12, 21, tzinfo=timezone.utc))
        return [dict(r) for r in self.db.execute(sql, args)]

    def test_rank_and_exclusions(self):
        rows = self.rows()
        self.assertEqual([(r["poster"], r["n"], r["position"]) for r in rows],
                         [("a", 2, 1), ("b", 1, 2), ("c", 1, 2)])
        self.db.execute("INSERT INTO replies VALUES (11,10,'d','d','2026-12-21 00:00:00','ok')")
        self.assertEqual(self.rows()[-1]["position"], 2)

    def test_jst_boundaries(self):
        now = datetime(2026, 12, 20, 15, tzinfo=timezone.utc)
        start, end = rank.bounds("week", now)
        self.assertEqual(start, int(now.timestamp()))
        self.assertEqual(end - start, 7 * 86400)
        start, end = rank.bounds("month", datetime(2026, 12, 31, 15, tzinfo=timezone.utc))
        self.assertEqual(start, int(datetime(2026, 12, 31, 15, tzinfo=timezone.utc).timestamp()))
        self.assertEqual(end - start, 31 * 86400)
        self.assertEqual(sum(r["n"] for r in self.rows("week")), 4)
        self.db.execute("INSERT INTO replies VALUES (30,10,'edge','edge','2026-12-20 14:59:59.9999','ok')")
        self.assertEqual(sum(r["n"] for r in self.rows("week")), 4)

    def test_import_retry_and_banned(self):
        payload = {"thread": {"id": 20}, "replies": [
            {"id": 20, "thread_id": 20, "poster_public_id": "banned", "user_id": "banned",
             "date": "2026-12-21T00:00:00Z", "content": "ok"}]}
        self.assertEqual(import_payload(self.db, 20, payload), 0)
        first = self.rows()
        import_payload(self.db, 20, payload)
        self.assertEqual(first, self.rows())
        self.assertEqual(missing_sources(self.db), [])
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

    def test_api_limit_and_own_rank(self):
        self.db.executemany("INSERT INTO replies VALUES (?, 10, ?, ?, '2026-12-21 00:00:00', 'ok')",
                            [(100 + i, f"user{i:03}", f"user{i:03}") for i in range(120)])
        async def query(sql, args=()):
            return [dict(r) for r in self.db.execute(sql, args)]
        with self.assertRaises(RuntimeError):
            immediate(rank.get_ranking(query, "all", "user119"))
        self.db.execute("UPDATE reply_rank_state SET value='1' WHERE name='ready'")
        result = immediate(rank.get_ranking(query, "all", "user119"))
        self.assertEqual(len(result["items"]), 100)
        self.assertIsNotNone(result["me"])
        self.assertEqual(result["me"]["rank"], 2)

    def test_conflicting_archive_is_rejected(self):
        payload = {"thread": {"id": 20}, "replies": [
            {"id": 20, "thread_id": 20, "poster_public_id": "a", "user_id": "a",
             "date": "2026-12-21 00:00:00"}]}
        import_payload(self.db, 20, payload)
        payload["replies"][0]["poster_public_id"] = "b"
        with self.assertRaises(ValueError):
            import_payload(self.db, 20, payload)
        self.assertEqual(self.db.execute("SELECT poster_public_id FROM reply_rank_archive").fetchone()[0], "a")


if __name__ == "__main__":
    unittest.main()
