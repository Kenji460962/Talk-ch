"""公式雑談スレの年度更新。すべて一時ディレクトリのSQLiteで実行する。"""
import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-official-thread-key-1234567890")

import official_thread as ot

# 本番の threads / replies の定義はリポジトリに無いため、コードの使い方から組んだ最小構成
SCHEMA = """
CREATE TABLE threads (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, ip_address TEXT,
    category TEXT, user_id TEXT, tags TEXT, created_at TEXT DEFAULT (datetime('now')));
CREATE TABLE replies (id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id INTEGER NOT NULL
    REFERENCES threads(id), author TEXT, content TEXT, user_id TEXT, is_admin INTEGER, role TEXT,
    image_url TEXT, ip_address TEXT, poster_public_id TEXT, date TEXT DEFAULT (datetime('now')),
    post_num INTEGER, visitor_token TEXT, visitor_dev TEXT, device_hash TEXT, fp TEXT);
CREATE UNIQUE INDEX idx_replies_thread_postnum ON replies(thread_id, post_num);
CREATE TABLE thread_favorites (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, thread_id INTEGER,
    created_at TEXT, last_opened_at TEXT, UNIQUE (user_id, thread_id));
CREATE TABLE page_views (path TEXT, thread_id INTEGER, visitor_token TEXT, referrer_host TEXT,
    device TEXT, browser TEXT, created_at TEXT DEFAULT (datetime('now')));
CREATE TABLE active_users (token TEXT PRIMARY KEY, location TEXT, last_seen TEXT, ip TEXT);
CREATE TABLE reports (id INTEGER PRIMARY KEY AUTOINCREMENT, reporter_id INTEGER, target_type TEXT,
    target_id TEXT, reason TEXT, detail TEXT, status TEXT DEFAULT 'open');
CREATE TABLE mod_proposals (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT, target_type TEXT,
    target_id TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE hidden_replies (reply_id INTEGER PRIMARY KEY, content TEXT);
CREATE TABLE archived_threads_index (thread_id INTEGER PRIMARY KEY, title TEXT, reply_count INTEGER,
    archived_at TEXT);
"""

SEED = """
INSERT INTO threads (id,title,ip_address,category,user_id,tags,created_at)
    VALUES (1,'【公式】雑談　2026','10.0.0.1','chat','OPID','["公式"]','2026-01-01 00:00:00'),
           (2,'固定2',NULL,'other',NULL,'[]','2026-01-01 00:00:00'),
           (7,'ふつうのスレ',NULL,'other',NULL,'[]','2026-02-01 00:00:00');
INSERT INTO replies (id,thread_id,author,content,image_url,poster_public_id,date,post_num)
    VALUES (10,1,'a','一つ目','/cdn/x.webp','P1','2026-01-01 00:00:01',1),
           (11,2,'b','固定2のレス',NULL,NULL,'2026-01-02 00:00:00',1),
           (15,1,'c','>>1 二つ目',NULL,NULL,'2026-03-01 12:00:00',2),
           (20,7,'d','他スレ',NULL,NULL,'2026-03-02 00:00:00',1),
           (21,1,'e','三つ目',NULL,NULL,'2026-12-31 14:59:00',5);
INSERT INTO thread_favorites (user_id,thread_id) VALUES (100,1),(100,7),(101,1);
INSERT INTO page_views (path,thread_id,visitor_token) VALUES ('/thread/1',1,'v'),('/thread/7',7,'v'),('/',NULL,'v');
INSERT INTO active_users VALUES ('t1','thread_1','2026-12-31',NULL),('t2','thread_7','2026-12-31',NULL);
INSERT INTO reports (target_type,target_id) VALUES ('thread','1'),('reply','1'),('thread','7');
INSERT INTO mod_proposals (action,target_type,target_id) VALUES ('delete','thread','1');
INSERT INTO hidden_replies VALUES (15,'原文');
INSERT INTO archived_threads_index VALUES (30,'昔のスレ',3,'2026-05-01');
"""

OTHER_TABLES = ["hidden_replies", "archived_threads_index"]


class RotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "t.db")
        self.sql(SCHEMA + SEED, script=True)
        ot.ensure_schema(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def sql(self, query, args=(), script=False):
        conn = sqlite3.connect(self.path)
        try:
            if script:
                conn.executescript(query)
                return None
            rows = conn.execute(query, args).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def dump(self):
        conn = sqlite3.connect(self.path)
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    def replies_without_thread(self, where):
        return self.sql("SELECT id,author,content,image_url,poster_public_id,date,post_num "
                        f"FROM replies WHERE {where} ORDER BY id")

    def test_moves_old_thread_and_creates_empty_id_1(self):
        before_replies = self.replies_without_thread("thread_id = 1")
        before_thread = self.sql("SELECT title,ip_address,category,user_id,tags,created_at FROM threads WHERE id=1")
        others = [self.sql(q) for q in (
            "SELECT * FROM threads WHERE id IN (2,7) ORDER BY id",
            "SELECT * FROM replies WHERE thread_id IN (2,7) ORDER BY id")]
        untouched = [self.sql(f"SELECT * FROM {t}") for t in OTHER_TABLES]

        result = ot.rotate(self.path, 2027)

        new = result["old_thread_id"]
        self.assertEqual(new, 31)   # アーカイブ済みの30より後
        self.assertEqual(self.sql("SELECT title,ip_address,category,user_id,tags,created_at FROM threads WHERE id=?", [new]),
                         before_thread)
        self.assertEqual(self.replies_without_thread(f"thread_id = {new}"), before_replies)
        self.assertEqual(self.sql("SELECT title,user_id,category FROM threads WHERE id=1"),
                         [("【公式】雑談　2027", "OPID", "chat")])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM replies WHERE thread_id=1"), [(0,)])
        self.assertEqual(others, [self.sql(q) for q in (
            "SELECT * FROM threads WHERE id IN (2,7) ORDER BY id",
            "SELECT * FROM replies WHERE thread_id IN (2,7) ORDER BY id")])
        self.assertEqual(untouched, [self.sql(f"SELECT * FROM {t}") for t in OTHER_TABLES])
        self.assertEqual(self.sql("PRAGMA foreign_key_check"), [])

    def test_related_data_follows_old_thread(self):
        new = ot.rotate(self.path, 2027)["old_thread_id"]
        self.assertEqual(self.sql("SELECT user_id,thread_id FROM thread_favorites ORDER BY id"),
                         [(100, new), (100, 7), (101, new)])
        self.assertEqual(self.sql("SELECT path,thread_id FROM page_views ORDER BY rowid"),
                         [(f"/thread/{new}", new), ("/thread/7", 7), ("/", None)])
        self.assertEqual(self.sql("SELECT target_type,target_id FROM reports ORDER BY id"),
                         [("thread", str(new)), ("reply", "1"), ("thread", "7")])
        self.assertEqual(self.sql("SELECT target_id FROM mod_proposals"), [(str(new),)])
        self.assertEqual(self.sql("SELECT location FROM active_users"), [("thread_7",)])

    def test_sequence_is_respected_and_advanced(self):
        self.sql("UPDATE sqlite_sequence SET seq=500 WHERE name='threads'")
        self.assertEqual(ot.rotate(self.path, 2027)["old_thread_id"], 501)
        self.sql("INSERT INTO threads (title) VALUES ('次の人のスレ')")
        self.assertEqual(self.sql("SELECT MAX(id) FROM threads"), [(502,)])

    def test_half_width_space_title_is_kept_as_is(self):
        self.sql("UPDATE threads SET title='【公式】雑談 2026' WHERE id=1")
        ot.rotate(self.path, 2027)
        self.assertEqual(self.sql("SELECT title FROM threads WHERE id=1"), [("【公式】雑談 2027",)])

    def test_production_threads_schema(self):
        self.sql("DROP TABLE threads")
        self.sql("CREATE TABLE threads (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, "
                 "ip_address TEXT, created_at DATETIME DEFAULT CURRENT_TIMESTAMP, category TEXT DEFAULT 'other', "
                 "is_pinned INTEGER DEFAULT 0, device_id TEXT, user_id TEXT, tags TEXT)")
        self.sql("INSERT INTO threads (id,title,is_pinned) VALUES (1,'【公式】雑談\u30002026',1),(2,'x',0),(7,'y',0)")
        new = ot.rotate(self.path, 2027)["old_thread_id"]
        self.assertEqual(self.sql("SELECT id,title,is_pinned FROM threads WHERE id IN (1,?) ORDER BY id", [new]),
                         [(1, "【公式】雑談\u30002027", 1), (new, "【公式】雑談\u30002026", 0)])

    def test_does_not_run_twice(self):
        ot.rotate(self.path, 2027)
        snapshot = self.dump()
        self.assertIsNone(ot.rotate(self.path, 2027))
        self.assertEqual(self.dump(), snapshot)

    def test_does_nothing_before_2027(self):
        snapshot = self.dump()
        self.assertIsNone(ot.rotate(self.path, 2026))
        self.assertEqual(self.dump(), snapshot)

    def test_following_years(self):
        first = ot.rotate(self.path, 2027)["old_thread_id"]
        self.sql("INSERT INTO replies (thread_id,content,post_num) VALUES (1,'2027のレス',1)")
        second = ot.rotate(self.path, 2028)["old_thread_id"]
        third = ot.rotate(self.path, 2029)["old_thread_id"]
        self.assertTrue(first < second < third)
        self.assertEqual(self.sql("SELECT title FROM threads WHERE id IN (?,?,?,1) ORDER BY id",
                                  [first, second, third]),
                         [("【公式】雑談　2029",), ("【公式】雑談　2026",), ("【公式】雑談　2027",), ("【公式】雑談　2028",)])
        self.assertEqual(self.sql("SELECT content FROM replies WHERE thread_id=?", [second]), [("2027のレス",)])

    def test_long_outage_skips_to_current_year(self):
        ot.rotate(self.path, 2027)
        ot.rotate(self.path, 2030)
        self.assertEqual(self.sql("SELECT title FROM threads WHERE id=1"), [("【公式】雑談　2030",)])
        self.assertEqual(self.sql("SELECT COUNT(*) FROM threads WHERE title LIKE '%2028' OR title LIKE '%2029'"), [(0,)])

    def assert_aborts(self, year=2027):
        snapshot = self.dump()
        with self.assertRaises(ot.RotationAbort):
            ot.rotate(self.path, year)
        self.assertEqual(self.dump(), snapshot)

    def test_aborts_on_unexpected_thread_at_id_1(self):
        for title in ("別のスレ", "【公式】雑談　2025", "【公式】雑談　2028", "【公式】雑談　2026 ", "【公式】雑談2026"):
            self.sql("UPDATE threads SET title=? WHERE id=1", [title])
            self.assert_aborts()

    def test_aborts_when_id_1_is_missing(self):
        self.sql("DELETE FROM replies WHERE thread_id=1")
        self.sql("DELETE FROM threads WHERE id=1")
        self.assert_aborts()

    def test_aborts_on_unknown_reference_table(self):
        self.sql("CREATE TABLE mystery (thread_id INTEGER)")
        self.assert_aborts()

    def test_rolls_back_on_midway_error(self):
        self.sql("CREATE TRIGGER boom BEFORE INSERT ON threads BEGIN SELECT RAISE(ABORT,'boom'); END")
        snapshot = self.dump()
        with self.assertRaises(sqlite3.DatabaseError):
            ot.rotate(self.path, 2027)      # コメント移動などの後、新スレ作成で失敗
        self.assertEqual(self.dump(), snapshot)

    def test_locked_database_changes_nothing_and_can_retry(self):
        holder = sqlite3.connect(self.path, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        real = sqlite3.connect
        with patch.object(ot.sqlite3, "connect", lambda p, **kw: real(p, **{**kw, "timeout": 0.1})):
            with self.assertRaises(sqlite3.OperationalError):
                ot.rotate(self.path, 2027)
        holder.execute("ROLLBACK")
        holder.close()
        self.assertIsNotNone(ot.rotate(self.path, 2027))

    def test_without_autoincrement(self):
        self.sql("DROP TABLE threads")
        self.sql("CREATE TABLE threads (id INTEGER PRIMARY KEY, title TEXT)")
        self.sql("INSERT INTO threads VALUES (1,'【公式】雑談　2026'),(2,'x'),(7,'y')")
        self.assertEqual(ot.rotate(self.path, 2027)["old_thread_id"], 31)

    def test_rehearsal_leaves_source_unchanged(self):
        self.sql("DROP TABLE official_thread_rotations")
        snapshot = self.dump()
        self.assertEqual(ot.rehearse(self.path, 2027)["moved_replies"], 3)
        self.assertEqual(self.dump(), snapshot)

    def test_year_is_judged_in_jst(self):
        utc = datetime.fromisoformat("2026-12-31T15:00:00+00:00")
        self.assertEqual(utc.astimezone(ot.JST).year, 2027)
        self.assertEqual(ot.seconds_until_next_year(datetime(2026, 12, 31, 23, 59, 59, tzinfo=ot.JST)), 1)


class AppTests(unittest.TestCase):
    """実際のアプリを一時DBで起動して、HTTP・WebSocket・起動時補完・定時実行を確認する。"""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("SQLITE_DB_PATH", os.path.join(tempfile.gettempdir(), "talkch-unused.db"))
        import app
        from fastapi.testclient import TestClient
        cls.app, cls.TestClient = app, TestClient

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "app.db")
        conn = sqlite3.connect(self.path)
        conn.executescript(SCHEMA + SEED + """
            DROP TABLE active_users;
            CREATE TABLE active_users (token TEXT PRIMARY KEY, location TEXT, last_seen TEXT);
            CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT, public_id TEXT,
                role TEXT, icon_path TEXT, password_hash TEXT, email TEXT);
            CREATE TABLE banned_ips (ip_address TEXT PRIMARY KEY);
            CREATE TABLE admin_messages (id INTEGER PRIMARY KEY, message TEXT);
        """)
        conn.close()
        self.patches = [patch.object(self.app, "SQLITE_DB_PATH", self.path),
                        patch.object(self.app, "_db_conn", None),
                        patch.object(self.app, "_verify_object_storage", self.nothing),
                        patch.object(self.app, "_storage_watch_loop", self.nothing),
                        patch.object(self.app.offerwall_gg_service, "validate_runtime_environment", lambda _p: None),
                        patch.object(self.app.offerwall_gg_service, "ensure_schema", self.nothing)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    @staticmethod
    async def nothing():
        return None

    def clock(self, start):
        began = time.monotonic()
        return patch.object(ot, "now_jst", lambda: start + timedelta(seconds=time.monotonic() - began))

    def query(self, sql):
        conn = sqlite3.connect(self.path)
        try:
            return conn.execute(sql).fetchall()
        finally:
            conn.close()

    def test_catches_up_on_startup_once(self):
        with self.clock(datetime(2027, 3, 1, tzinfo=ot.JST)):
            for _ in range(2):              # 再起動しても1回だけ
                with self.TestClient(self.app.app):
                    pass
        self.assertEqual(self.query("SELECT title FROM threads WHERE id=1"), [("【公式】雑談　2027",)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM threads"), [(4,)])
        self.assertEqual(self.query("SELECT year FROM official_thread_rotations"), [(2027,)])

    def test_midnight_resets_old_sockets_and_rejects_stale_tabs(self):
        from starlette.websockets import WebSocketDisconnect
        with self.clock(datetime(2026, 12, 31, 23, 59, 57, tzinfo=ot.JST)):
            with self.TestClient(self.app.app, base_url="https://testserver") as client:
                self.assertEqual(self.query("SELECT title FROM threads WHERE id=1"), [("【公式】雑談　2026",)])
                with client.websocket_connect("/ws/thread/1?tg=") as old, \
                        client.websocket_connect("/ws/thread/7?tg=") as other:
                    # 定時実行のループが 00:00 に動くのを、そのまま待つ
                    while True:
                        message = old.receive_json()
                        if message["type"] == "thread_reset":
                            break
                    self.assertEqual(message["reason"], "thread_replaced")
                    self.assertNotIn(1, self.app.manager.active_connections)
                    self.assertEqual(len(self.app.manager.active_connections[7]), 1)
                    other.send_text("ping")
                    while other.receive_json()["type"] != "pong":
                        pass
                self.assertEqual(ot.generation(1), "2027")

                # 古い画面(世代なし)の再接続・追っかけ取得・投稿は拒否される
                with client.websocket_connect("/ws/thread/1") as stale:
                    while stale.receive_json()["type"] != "thread_reset":
                        pass
                    with self.assertRaises(WebSocketDisconnect):
                        while True:
                            stale.receive_json()
                self.assertEqual(client.get("/thread/1/get_new_replies?after_id=0").status_code, 409)
                self.assertEqual(client.post("/thread/1", data={"content": "古いタブ"}).status_code, 409)
                self.assertEqual(self.query("SELECT COUNT(*) FROM replies WHERE thread_id=1"), [(0,)])

                # 再読み込み後の画面は普通に使える
                page = client.get("/thread/1")
                self.assertEqual(page.status_code, 200)
                self.assertIn('name="tg" value="2027"', page.text)
                self.assertIn('const threadGen = "2027"', page.text)
                self.assertEqual(client.get("/thread/1/get_new_replies?after_id=0&tg=2027").status_code, 200)
                posted = client.post("/thread/1", data={"content": "あけおめ", "tg": "2027"})
                self.assertEqual(posted.status_code, 200, posted.text)
                self.assertEqual(self.query("SELECT content,post_num FROM replies WHERE thread_id=1"),
                                 [("あけおめ", 1)])
                moved = self.query("SELECT old_thread_id FROM official_thread_rotations")[0][0]
                self.assertIn("三つ目", client.get(f"/thread/{moved}").text)
                self.assertEqual(ot.protected_thread_ids(), [moved])

    def test_moved_thread_is_not_auto_archived(self):
        archive = os.path.join(self.tmp.name, "archive")
        os.mkdir(archive)
        with self.clock(datetime(2027, 3, 1, tzinfo=ot.JST)), \
                patch.dict(os.environ, {"TALKCH_ARCHIVE_DIR": archive}), \
                patch.object(self.app, "ARCHIVE_SECRET", "s"):
            with self.TestClient(self.app.app, base_url="https://testserver") as client:
                moved = ot.protected_thread_ids()[0]
                conn = sqlite3.connect(self.path)
                conn.execute("UPDATE replies SET date='2020-01-01'")
                conn.commit()
                conn.close()
                res = client.post("/internal/archive-old-threads", headers={"X-Archive-Secret": "s"})
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["archived_thread_ids"], [7])
        self.assertEqual(self.query(f"SELECT COUNT(*) FROM replies WHERE thread_id={moved}"), [(3,)])

    def test_post_in_flight_across_rotation_is_not_saved(self):
        with self.clock(datetime(2027, 3, 1, tzinfo=ot.JST)):
            with self.TestClient(self.app.app, base_url="https://testserver") as client:
                # 入口の確認は通過した(古い世代のまま)が、書き込み前に更新が済んだ状況を作る
                with patch.object(ot, "generation", lambda _tid: ""):
                    res = client.post("/thread/1", data={"content": "処理中の投稿"})
                self.assertEqual(res.status_code, 409, res.text)
        self.assertEqual(self.query("SELECT COUNT(*) FROM replies WHERE thread_id=1"), [(0,)])


if __name__ == "__main__":
    unittest.main()
