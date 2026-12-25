import asyncio
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-123456789012345678901234567890")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

import aiosqlite
import httpx
import app
import load_control as load


class ReplyRankingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE replies(id INTEGER PRIMARY KEY, poster_public_id TEXT);
            CREATE TABLE users(public_id TEXT PRIMARY KEY, username TEXT, icon_path TEXT);
            INSERT INTO users VALUES ('a','Alice',''),('b','Bob',''),('c','Carol','');
            INSERT INTO replies VALUES (1,'a'),(2,'a'),(3,'b'),(4,'c'),(5,NULL);
        """)

    def test_profile_totals_and_standard_ties(self):
        sql, params = app._profile_lifetime_sql()
        rows = [dict(row) for row in self.db.execute(sql, params)]
        self.assertEqual([(r["poster"], r["n"], r["position"]) for r in rows],
                         [("a", 2, 1), ("b", 1, 2), ("c", 1, 2)])
        self.assertEqual(app._profile_rank_row(rows[0])["profile_url"], "/profile/a")

    def test_top_100_and_member_outside_top_100(self):
        self.db.executemany("INSERT INTO replies VALUES (?, ?)",
                            [(100 + i, f"user{i:03}") for i in range(120)])
        sql, params = app._profile_lifetime_sql()
        self.assertEqual(len(list(self.db.execute(sql, params))), 100)
        sql, params = app._profile_lifetime_sql("user119")
        rows = [dict(row) for row in self.db.execute(sql, params)]
        self.assertEqual(len(rows), 101)
        own = next(row for row in rows if row["poster"] == "user119")
        self.assertEqual(own["position"], 2)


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
            CREATE TABLE banned_ips(ip_address TEXT PRIMARY KEY);
            CREATE TABLE banned_tokens(token TEXT PRIMARY KEY);
            CREATE TABLE banned_devices(ip_key TEXT, device_hash TEXT);
            CREATE TABLE banned_fps(fp TEXT PRIMARY KEY);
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
        app._db_runtime_ready = True

    async def asyncTearDown(self):
        app._db_runtime_ready = False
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

    async def test_empty_result_is_distinct_from_read_failure(self):
        for pooled in (True, False):
            with self.subTest(pooled=pooled), patch.object(
                app, "_read_pool", app._read_pool if pooled else None
            ):
                self.assertEqual(await app.execute_query("SELECT id FROM users WHERE id = -1"), [])
                with self.assertRaises(app.DatabaseQueryError) as raised:
                    await app.execute_query("SELECT * FROM table_that_does_not_exist")
                self.assertIsInstance(raised.exception.__cause__, aiosqlite.Error)
                self.assertEqual(await app.execute_query("SELECT 1 AS ok"), [{"ok": 1}])

    async def test_failed_write_rolls_back_and_connection_is_reusable(self):
        conn = await app._get_db_conn()
        await conn.execute("CREATE TABLE unique_test(value INTEGER UNIQUE)")
        await conn.commit()
        self.assertEqual(await app.execute_query("INSERT INTO unique_test VALUES (?)", [1]), [])
        with self.assertRaises(app.DatabaseQueryError) as raised:
            await app.execute_query("INSERT INTO unique_test VALUES (?)", [1])
        self.assertIsInstance(raised.exception.__cause__, aiosqlite.IntegrityError)
        self.assertFalse(conn.in_transaction)
        await app.execute_query("INSERT INTO unique_test VALUES (?)", [2])
        self.assertEqual(await app.execute_query("SELECT value FROM unique_test ORDER BY value"),
                         [{"value": 1}, {"value": 2}])

    async def test_ban_check_failure_rejects_request(self):
        with patch.object(app, "execute_query", AsyncMock(side_effect=app.DatabaseQueryError("failed"))), \
             patch.object(app, "_BANNED_IP_CACHE", {}), \
             patch.object(app, "_BANNED_VISITOR_CACHE", {}):
            transport = httpx.ASGITransport(app=app.app, client=("192.0.2.123", 1234))
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get("/thread/1/get_new_replies")
            self.assertEqual(response.status_code, 503)

    async def test_login_database_failure_is_not_invalid_credentials(self):
        with patch.object(app, "execute_query", AsyncMock(side_effect=app.DatabaseQueryError("failed"))):
            with self.assertRaises(app.DatabaseQueryError):
                await app._authenticate_user("test", "password")

    async def test_profile_ranking_query_uses_sql_and_bound_params(self):
        calls = []

        async def query(sql, params):
            calls.append((sql, params))
            return []

        with patch.object(app, "execute_query", query):
            self.assertEqual(await app._fetch_profile_lifetime_rows("member-1"), [])
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0][0], str)
        self.assertEqual(calls[0][1], ["member-1"])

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

    async def test_cancelled_direct_transaction_rolls_back(self):
        conn = await app._get_db_conn()
        await conn.execute("CREATE TABLE tx_test(value INTEGER)")
        await conn.commit()
        started, resume = threading.Event(), threading.Event()
        def slow():
            started.set()
            resume.wait(2)
            return 1
        await conn.create_function("slow_test", 0, slow)
        async def transaction():
            async with app._db_lock:
                await conn.execute("INSERT INTO tx_test VALUES (1)")
                await conn.execute("INSERT INTO tx_test VALUES (slow_test())")
                await conn.commit()
        task = asyncio.create_task(transaction())
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        task.cancel()
        asyncio.get_running_loop().call_later(0.05, resume.set)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(conn.in_transaction)
        async with app._db_lock:
            await conn.execute("INSERT INTO tx_test VALUES (2)")
            await conn.commit()
        self.assertEqual(await app.execute_query("SELECT value FROM tx_test"), [{"value": 2}])

    async def test_uncommitted_transaction_is_rolled_back_on_exit(self):
        conn = await app._get_db_conn()
        await conn.execute("CREATE TABLE tx_test(value INTEGER)")
        await conn.commit()
        async with app._db_lock:
            await conn.execute("INSERT INTO tx_test VALUES (1)")
        self.assertFalse(conn.in_transaction)
        self.assertEqual(await app.execute_query("SELECT value FROM tx_test"), [])

    async def test_direct_transaction_deadline_rolls_back(self):
        conn = await app._get_db_conn()
        await conn.execute("CREATE TABLE tx_test(value INTEGER)")
        await conn.commit()
        with patch.object(app, "_db_runtime_ready", True), patch.object(load, "DB_TRANSACTION", 0.05):
            with self.assertRaises(load.DatabaseBusy):
                async with app._db_lock:
                    await conn.execute("INSERT INTO tx_test VALUES (1)")
                    await conn.execute(
                        "INSERT INTO tx_test SELECT sum(x) FROM (WITH RECURSIVE n(x) AS "
                        "(VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT x FROM n)")
                    await conn.commit()
        self.assertFalse(conn.in_transaction)
        self.assertEqual(await app.execute_query("SELECT value FROM tx_test"), [])
        async with app._db_lock:
            await conn.execute("INSERT INTO tx_test VALUES (2)")
            await conn.commit()
        self.assertEqual(await app.execute_query("SELECT value FROM tx_test"), [{"value": 2}])

    async def test_points_transfer_is_atomic_and_idempotent(self):
        conn = await app._get_db_conn()
        await conn.executescript("""
            ALTER TABLE users ADD COLUMN points INTEGER NOT NULL DEFAULT 0;
            INSERT INTO users(id, public_id, points) VALUES(1,'a',100),(2,'b',0);
        """)
        await app.points_service.ensure_schema()
        result = await app.points_service.transfer_points(1, 2, 30, idempotency_key="test:transfer")
        self.assertTrue(result["success"])
        duplicate = await app.points_service.transfer_points(1, 2, 30, idempotency_key="test:transfer")
        self.assertTrue(duplicate["duplicate"])
        failed = await app.points_service.transfer_points(1, 999, 10, idempotency_key="test:missing")
        self.assertFalse(failed["success"])
        self.assertEqual(await app.points_service.get_balance(1), 70)
        self.assertEqual(await app.points_service.get_balance(2), 30)
        self.assertFalse(conn.in_transaction)

    async def test_game_finish_only_once(self):
        conn = await app._get_db_conn()
        await conn.executescript("""
            CREATE TABLE test_game(room_code TEXT PRIMARY KEY, status TEXT, winner TEXT, updated_at TEXT);
            INSERT INTO test_game VALUES('ABC123','playing',NULL,NULL);
        """)
        with patch.dict(app.game_service._RESIGNABLE_TABLES, {"test_game": False}):
            results = await asyncio.gather(
                app.game_service._finish_room_if_playing("test_game", "ABC123", "a"),
                app.game_service._finish_room_if_playing("test_game", "ABC123", "b"))
        self.assertEqual(sorted(results), [False, True])
        self.assertFalse(conn.in_transaction)

    async def test_dm_poll_checks_conversation_membership(self):
        conn = await app._get_db_conn()
        await conn.executescript("""
            ALTER TABLE users ADD COLUMN username TEXT;
            INSERT INTO users(id, public_id, username) VALUES(2,'b','B'),(3,'c','C');
            CREATE TABLE dm_conversations(id INTEGER PRIMARY KEY, user_a_id, user_b_id);
            CREATE TABLE dm_messages(id INTEGER PRIMARY KEY, conversation_id, sender_id,
                content, created_at, image_key, reply_to_id, read_at);
            INSERT INTO dm_conversations VALUES(1,2,3);
            INSERT INTO dm_messages VALUES(1,1,2,'private','2026-01-01 00:00:00',NULL,NULL,NULL);
        """)
        request = SimpleNamespace(query_params={"after_id": "0"})
        with patch.object(app, "_require_member", AsyncMock(return_value=(1, None))), \
             patch.object(app, "_user_id_by_public_id", AsyncMock(return_value=2)):
            result = await app.api_dm_poll(request, "b")
        self.assertEqual(result["messages"], [])

    async def test_password_hash_round_trip(self):
        hashed = await app.pw_hash("test-password-123")
        self.assertTrue(await app.pw_check(hashed, "test-password-123"))
        self.assertFalse(await app.pw_check(hashed, "incorrect"))


class PeerTests(unittest.IsolatedAsyncioTestCase):
    async def test_thread_websocket_reconnect_releases_resources(self):
        scope = {"type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
                 "scheme": "ws", "path": "/ws/thread/123", "raw_path": b"/ws/thread/123",
                 "query_string": b"", "headers": [], "client": ("192.0.2.6", 1234),
                 "server": ("test", 80), "subprotocols": []}
        who = {"id": "g:test", "guest": True, "guest_id": "test", "username": "guest"}
        before = app.flood_guard._ws_total
        with patch.object(app, "_ip_from_ws", return_value="192.0.2.6"), \
             patch.object(app, "ws_is_banned", AsyncMock(return_value=False)), \
             patch.object(app, "_thread_ws_identity", AsyncMock(return_value=who)):
            for _ in range(2):
                incoming, outgoing = asyncio.Queue(), asyncio.Queue()
                await incoming.put({"type": "websocket.connect"})
                task = asyncio.create_task(app.app(dict(scope), incoming.get, outgoing.put))
                accepted = await asyncio.wait_for(outgoing.get(), 2)
                self.assertEqual(accepted["type"], "websocket.accept")
                await incoming.put({"type": "websocket.receive", "text": "ping"})
                while True:
                    message = await asyncio.wait_for(outgoing.get(), 2)
                    if message.get("text") == '{"type":"pong"}':
                        break
                await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.wait_for(task, 2)
                self.assertNotIn(123, app.manager.active_connections)
                self.assertEqual(app.flood_guard._ws_total, before)
                self.assertEqual(load.gauges["ws_admitted"], 0)
                self.assertEqual(load.gauges["ws_connections"], 0)

    async def test_game_broadcast_final_releases_peer(self):
        class Socket:
            def __init__(self):
                self.sent = []
            async def accept(self):
                pass
            async def send_text(self, text):
                self.sent.append(text)
            async def close(self, code=1000):
                pass
        manager = app.game_service.game_chat_manager
        ws = Socket()
        peer = await manager.connect("test:123", ws, {"role": "spectator", "uid": "x"})
        await manager.broadcast_local("test:123", {"type": "msg"})
        await manager.broadcast_local("test:123", {"type": "closed"})
        await asyncio.wait_for(peer.dead.wait(), 1)
        await peer.wait_closed()
        self.assertEqual([__import__("json").loads(x)["type"] for x in ws.sent], ["msg", "closed"])
        self.assertNotIn("test:123", manager.rooms)
        self.assertEqual(load.gauges["ws_connections"], 0)

    async def test_dm_cancel_during_ban_check_releases_ticket(self):
        entered = asyncio.Event()
        class Socket:
            session = {"member_id": 87654321}
            cookies = {}
        async def ban_check(ws):
            entered.set()
            await asyncio.sleep(10)
        before = dict(app.ws_guard._dm_ip)
        with patch.object(app, "_ip_from_ws", return_value="192.0.2.5"), \
             patch.object(app, "ws_is_banned", ban_check):
            task = asyncio.create_task(app.dm_ws(Socket()))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(app.ws_guard._dm_ip, before)
        self.assertNotIn(87654321, app._dm_ws_count["by_member"])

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
