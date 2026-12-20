import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-123456789012345678901234567890")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

import aiosqlite
import httpx
import app
import load_control as load


class CursorTests(unittest.TestCase):
    def test_cursor_validation(self):
        for value in ("", "-1", "+1", " 1", "1.0", "１２", "9" * 20, "9223372036854775808"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                load.parse_after_id(value)
        self.assertEqual(load.parse_after_id(None), 0)
        self.assertEqual(load.parse_after_id("9223372036854775807"), 2**63 - 1)

    def test_route_budgets(self):
        self.assertEqual(load.classify("POST", "/login"), "login")
        self.assertEqual(load.classify("GET", "/api/chat/list"), "chat_list")
        self.assertEqual(load.classify("POST", "/api/dm/abc/send"), "dm_write")
        self.assertEqual(load.classify("POST", "/thread/1"), "post")
        self.assertEqual(load.classify("GET", "/thread/1/get_new_replies"), "replies")


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path_patch = patch.object(app, "SQLITE_DB_PATH", str(Path(self.tmp.name) / "test.db"))
        self.path_patch.start()
        conn = await app._get_db_conn()
        await conn.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY, public_id TEXT, icon_path TEXT);
            CREATE TABLE threads(id INTEGER PRIMARY KEY, ip_address TEXT, user_id INTEGER);
            CREATE TABLE replies(id INTEGER PRIMARY KEY, thread_id INTEGER, content TEXT,
                user_id INTEGER, poster_public_id TEXT, post_num INTEGER);
            CREATE INDEX replies_thread ON replies(thread_id, id);
            INSERT INTO threads VALUES(1, '', 1);
        """)
        await conn.executemany(
            "INSERT INTO replies VALUES(?, 1, 'hello', 1, NULL, ?)",
            [(i, i) for i in range(1, 206)])
        await conn.commit()
        await app._init_read_pool()

    async def asyncTearDown(self):
        await app._close_read_pool()
        if app._db_conn:
            await app._db_conn.close()
        app._db_conn = None
        self.path_patch.stop()
        self.tmp.cleanup()

    async def test_reply_pages_and_invalid_cursor(self):
        with patch.object(app, "is_banned_request", AsyncMock(return_value=False)), \
             patch.object(app, "_attach_reply_fonts", AsyncMock(return_value=None)):
            transport = httpx.ASGITransport(app=app.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                first = await client.get("/thread/1/get_new_replies?after_id=0")
                self.assertEqual(first.status_code, 200, first.text)
                data = first.json()
                self.assertEqual(len(data["replies"]), 200)
                self.assertEqual(data["next_after_id"], 200)
                second = await client.get("/thread/1/get_new_replies?after_id=200")
                self.assertEqual([r["id"] for r in second.json()["replies"]], list(range(201, 206)))
                self.assertIsNone(second.json()["next_after_id"])
                for cursor in ("-1", "bad", "9223372036854775808"):
                    response = await client.get("/thread/1/get_new_replies", params={"after_id": cursor})
                    self.assertEqual(response.status_code, 400)

    async def test_query_deadline_and_connection_reuse(self):
        with patch.object(load, "DB_QUERY", 0.1):
            with self.assertRaises(load.DatabaseBusy):
                await app.execute_query(
                    "SELECT sum(x) FROM (WITH RECURSIVE n(x) AS "
                    "(VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT x FROM n)")
        self.assertEqual(await app.execute_query("SELECT 1 AS ok"), [{"ok": 1}])

    async def test_chat_list_caps_unread_work(self):
        conn = await app._get_db_conn()
        await conn.executescript("""
            ALTER TABLE users ADD COLUMN username TEXT;
            INSERT INTO users VALUES(2, 'other', NULL, 'Other');
            CREATE TABLE dm_conversations(id, user_a_id, user_b_id, last_message_at);
            CREATE TABLE dm_messages(id, conversation_id, sender_id, content, image_key, read_at);
            CREATE TABLE group_chats(id, name, icon_path, last_message_at, created_at);
            CREATE TABLE group_members(group_id, user_id, last_read_id, join_after_id);
            CREATE TABLE group_messages(id, group_id, sender_id, content, image_key);
            INSERT INTO dm_conversations VALUES(1, 1, 2, '2026-01-01 00:00:00');
            INSERT INTO group_chats VALUES(1, 'Group', NULL, '2026-01-01 00:00:00', '2026-01-01');
            INSERT INTO group_members VALUES(1, 1, 0, 0);
        """)
        await conn.executemany("INSERT INTO dm_messages VALUES(?,1,2,'hi',NULL,NULL)",
                               [(i,) for i in range(1, 151)])
        await conn.executemany("INSERT INTO group_messages VALUES(?,1,2,'hi',NULL)",
                               [(i,) for i in range(1, 151)])
        await conn.commit()
        items = await app._build_chat_items(1)
        self.assertEqual([item["unread_count"] for item in items], [100, 100])

    async def test_lock_timeout_and_recovery(self):
        lock = load.BoundedLock()
        with patch.object(load, "DB_WAIT", 0.05):
            async with lock:
                with self.assertRaises(load.DatabaseBusy):
                    async with lock:
                        pass
            async with lock:
                pass

    async def test_cancelled_sql_keeps_connection_owned(self):
        finished = asyncio.Event()
        conn = await app._get_db_conn()
        async def operation():
            await asyncio.sleep(0.05)
            finished.set()
        task = asyncio.create_task(load.run_sql(conn, operation))
        await asyncio.sleep(0.01)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(finished.is_set())
        self.assertEqual(await app.execute_query("SELECT 1 AS ok"), [{"ok": 1}])


class PeerTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_peer_is_disconnected(self):
        class Socket:
            async def send_text(self, text):
                await asyncio.sleep(10)
            async def close(self, code=1000):
                pass
        dead = []
        with patch.object(app, "WS_SEND_TIMEOUT", 0.02):
            peer = app._WSPeer(Socket(), lambda p: dead.append(p))
            peer.start()
            peer.enqueue("hello")
            await asyncio.wait_for(peer.dead.wait(), 1)
            await peer.wait_closed()
        self.assertEqual(dead, [peer])
        self.assertEqual(load.gauges["ws_connections"], 0)

    async def test_queue_overflow_releases_resources(self):
        class Socket:
            async def close(self, code=1000):
                pass
        dead = []
        peer = app._WSPeer(Socket(), lambda p: dead.append(p))
        peer.start()
        for _ in range(app.WS_SEND_QUEUE_MAX):
            self.assertTrue(peer.enqueue("test"))
        self.assertFalse(peer.enqueue("overflow"))
        await peer.wait_closed()
        self.assertEqual(dead, [peer])
        self.assertEqual(load.gauges["ws_queue_bytes"], 0)
        self.assertEqual(load.gauges["ws_queue_messages"], 0)
        self.assertEqual(load.gauges["ws_connections"], 0)


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_work_limit_releases_on_cancel(self):
        entered = asyncio.Event()
        async def downstream(scope, receive, send):
            entered.set()
            await asyncio.sleep(10)
        middleware = load.WorkLimitMiddleware(downstream)
        scope = {"type": "http", "method": "GET", "path": "/api/chat/list"}
        async def send(message):
            pass
        task = asyncio.create_task(middleware(scope, None, send))
        await entered.wait()
        self.assertEqual(middleware.buckets["chat_list"].active, 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(middleware.buckets["chat_list"].active, 0)

    async def test_websocket_cap_rejects_before_downstream(self):
        messages = []
        async def downstream(*args):
            self.fail("unexpected admission")
        async def send(message):
            messages.append(message)
        middleware = load.WorkLimitMiddleware(downstream)
        with patch.object(load, "WS_TOTAL", 0):
            await middleware({"type": "websocket"}, None, send)
        self.assertEqual(messages[0]["code"], 1013)
