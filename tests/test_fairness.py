import asyncio
import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("FLASK_SECRET_KEY", "test-only-123456789012345678901234567890")
os.environ.setdefault("AWS_EC2_METADATA_DISABLED", "true")

import app
import flood_guard
import load_control as load
import ws_guard
import aiosqlite


class FairnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_client_cannot_consume_shared_route_budget(self):
        calls = []
        async def downstream(scope, receive, send):
            calls.append(scope["headers"])
        async def send(message):
            pass
        middleware = load.WorkLimitMiddleware(downstream)
        def scope(token):
            return {"type": "http", "method": "GET", "path": "/api/chat/list",
                    "headers": [(b"cookie", ("user_bbs_token=" + token).encode())],
                    "client": ("192.0.2.1", 1234)}
        for _ in range(100):
            await middleware(scope("attacker1234567890"), None, send)
        await middleware(scope("normaluser1234567890"), None, send)
        self.assertEqual(len(calls), 5)
        self.assertIn(b"normaluser", calls[-1][0][1])

    async def test_identity_cannot_exhaust_other_message_budget(self):
        first = SimpleNamespace(keys=[("m", 1)], ipk="unknown")
        second = SimpleNamespace(keys=[("m", 2)], ipk="unknown")
        with patch.object(load, "_ws_id_buckets", __import__("collections").OrderedDict()), \
             patch.object(load, "ws_messages", load.Bucket(1, 10)), \
             patch.object(load, "ws_pings", load.Bucket(1, 10)), \
             patch.object(load, "WS_ID_BURST", 3):
            self.assertEqual(sum(load.allow_ws_message(first) for _ in range(100)), 3)
            self.assertTrue(load.allow_ws_message(second))
            self.assertTrue(load.allow_ws_message(second, lightweight=True))
            load.ws_messages.tokens = 0
            self.assertTrue(load.allow_ws_message(first, lightweight=True))

    async def test_member_connections_do_not_share_ip_capacity(self):
        before = flood_guard._ws_total
        with patch.object(flood_guard, "WS_PER_MEMBER", 2), patch.object(flood_guard, "WS_PER_IP", 1):
            self.assertTrue(flood_guard.ws_acquire("192.0.2.1", "token12345678", 1001))
            self.assertTrue(flood_guard.ws_acquire("192.0.2.1", "token87654321", 1002))
            self.assertTrue(flood_guard.ws_acquire("192.0.2.1", "another123456", 1001))
            self.assertFalse(flood_guard.ws_acquire("192.0.2.1", "rotated123456", 1001))
            flood_guard.ws_release("192.0.2.1", "token12345678", 1001)
            flood_guard.ws_release("192.0.2.1", "token87654321", 1002)
            flood_guard.ws_release("192.0.2.1", "another123456", 1001)
        self.assertEqual(flood_guard._ws_total, before)

    async def test_cancel_and_exception_release_connection_slots(self):
        class Socket:
            cookies = {"user_bbs_token": "cleanup123456789"}
        entered = asyncio.Event()
        async def blocked(*args):
            entered.set()
            await asyncio.sleep(30)
        before = flood_guard._ws_total
        counts = dict(flood_guard._ws_count)
        with patch.object(app, "_ip_from_ws", return_value="192.0.2.244"), \
             patch.object(app, "_ws_session_member", return_value=987654321), \
             patch.object(app, "_thread_ws_body", side_effect=blocked):
            task = asyncio.create_task(app.thread_ws(Socket(), 1))
            await entered.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with patch.object(app, "_ip_from_ws", return_value="192.0.2.245"), \
             patch.object(app, "_ws_session_member", return_value=987654322), \
             patch.object(app.game_service, "_game_chat_body", side_effect=RuntimeError("test")):
            with self.assertRaises(RuntimeError):
                await app.game_service.game_chat_ws(Socket(), "othello", "ABC123")
        self.assertEqual(flood_guard._ws_total, before)
        self.assertEqual(flood_guard._ws_count, counts)

    async def test_reader_pressure_recovers(self):
        pool = asyncio.Queue()
        pool.put_nowait(object())
        pool.put_nowait(object())
        with patch.object(load, "DB_WAIT", 0.05):
            first = await load.borrow_reader(pool)
            normal = await load.borrow_reader(pool)
            with self.assertRaises(load.DatabaseBusy):
                await load.borrow_reader(pool)
            pool.put_nowait(first)
            pool.put_nowait(normal)
            recovered = await load.borrow_reader(pool)
            pool.put_nowait(recovered)
        self.assertEqual(load.gauges["reader_waiters"], 0)

    async def test_pressure_enters_and_clears(self):
        ticks = 0
        async def tick(_):
            nonlocal ticks
            ticks += 1
            if ticks == 4:
                self.assertTrue(load.pressure)
            if ticks == 7:
                self.assertFalse(load.pressure)
                raise asyncio.CancelledError()
        process = SimpleNamespace(memory_info=lambda: SimpleNamespace(rss=1000))
        memory = SimpleNamespace(available=10**9, percent=20)
        with patch.object(load, "pressure", False), patch.object(load, "sample", {}), \
             patch.object(load.psutil, "Process", return_value=process), \
             patch.object(load.psutil, "virtual_memory", return_value=memory), \
             patch.object(load.psutil, "cpu_percent", side_effect=[0, 99, 99, 99, 10, 10, 10]), \
             patch.object(load, "open", side_effect=OSError, create=True), \
             patch.object(load.asyncio, "sleep", side_effect=tick):
            with self.assertRaises(asyncio.CancelledError):
                await load.monitor()

    async def test_slow_sql_does_not_poison_readers(self):
        pool = asyncio.Queue()
        connections = [await aiosqlite.connect(":memory:") for _ in range(2)]
        for conn in connections:
            pool.put_nowait(conn)
        entered = asyncio.Queue()
        async def slow_read():
            conn = await load.borrow_reader(pool)
            await entered.put(True)
            try:
                await load.run_sql(conn, lambda: conn.execute_fetchall(
                    "WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n "
                    "WHERE x<100000000) SELECT sum(x) FROM n"))
            except aiosqlite.OperationalError:
                pass
            finally:
                pool.put_nowait(conn)
        try:
            with patch.object(load, "DB_QUERY", 0.2), patch.object(load, "DB_WAIT", 0.05):
                jobs = [asyncio.create_task(slow_read()) for _ in connections]
                for _ in connections:
                    await entered.get()
                with self.assertRaises(load.DatabaseBusy):
                    await load.borrow_reader(pool)
                await asyncio.gather(*jobs)
                conn = await load.borrow_reader(pool)
                try:
                    self.assertEqual((await load.run_sql(conn, lambda: conn.execute_fetchall("SELECT 1")))[0][0], 1)
                finally:
                    pool.put_nowait(conn)
        finally:
            for conn in connections:
                await conn.close()
        self.assertEqual(load.gauges["reader_waiters"], 0)

    async def test_reader_identity_reserves_capacity_for_others(self):
        entered, resume = asyncio.Event(), asyncio.Event()
        async def hold(identity):
            token = load._db_identity.set(identity)
            try:
                async with load.reader_identity_slot():
                    entered.set()
                    await resume.wait()
            finally:
                load._db_identity.reset(token)
        first = asyncio.create_task(hold(("member", 1)))
        await entered.wait()
        token = load._db_identity.set(("member", 1))
        try:
            with patch.object(load, "DB_WAIT", 0.05):
                with self.assertRaises(load.DatabaseBusy):
                    async with load.reader_identity_slot():
                        self.fail("same identity entered twice")
            other = load._db_identity.set(("member", 2))
            try:
                async with load.reader_identity_slot():
                    pass
            finally:
                load._db_identity.reset(other)
        finally:
            load._db_identity.reset(token)
            resume.set()
            await first
        self.assertFalse(load._reader_slots)
        self.assertEqual(load.gauges["reader_identity_waiters"], 0)

    async def test_normal_read_while_one_member_runs_slow_sql(self):
        pool = asyncio.Queue()
        conns = [await aiosqlite.connect(":memory:") for _ in range(2)]
        for conn in conns:
            conn.row_factory = aiosqlite.Row
            pool.put_nowait(conn)
        async def query(identity, sql):
            reset = load._db_identity.set(identity)
            try:
                return await app.execute_query(sql)
            finally:
                load._db_identity.reset(reset)
        slow = ("SELECT sum(x) FROM (WITH RECURSIVE n(x) AS "
                "(VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT x FROM n)")
        try:
            with patch.object(app, "_read_pool", pool), patch.object(load, "DB_QUERY", 0.4), \
                 patch.object(load, "DB_WAIT", 0.15):
                first = asyncio.create_task(query(("member", 1), slow))
                while pool.qsize() == 2:
                    await asyncio.sleep(0.001)
                second = asyncio.create_task(query(("member", 1), "SELECT 1 AS n"))
                self.assertEqual(await query(("member", 2), "SELECT 2 AS n"), [{"n": 2}])
                with self.assertRaises(load.DatabaseBusy):
                    await second
                with self.assertRaises(load.DatabaseBusy):
                    await first
                self.assertEqual(await query(("member", 2), "SELECT 3 AS n"), [{"n": 3}])
        finally:
            for conn in conns:
                await conn.close()
        self.assertFalse(load._reader_slots)

    async def test_many_websockets_and_cleanup(self):
        before = flood_guard._ws_total
        who = {"id": "g:test", "guest": True, "guest_id": "test", "username": "guest"}
        sockets = []
        async def connect(i):
            path = "/ws/thread/987654"
            scope = {"type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
                     "scheme": "ws", "path": path, "raw_path": path.encode(), "query_string": b"",
                     "headers": [(b"cookie", ("user_bbs_token=token%012d" % i).encode())],
                     "client": ("192.0.2.%d" % (i + 1), 1234), "server": ("test", 80), "subprotocols": []}
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            await incoming.put({"type": "websocket.connect"})
            task = asyncio.create_task(app.app(scope, incoming.get, outgoing.put))
            message = await asyncio.wait_for(outgoing.get(), 5)
            self.assertEqual(message["type"], "websocket.accept")
            sockets.append((incoming, outgoing, task))
        with patch.object(app, "ws_is_banned", AsyncMock(return_value=False)), \
             patch.object(app, "_thread_ws_identity", AsyncMock(return_value=who)):
            try:
                await asyncio.gather(*(connect(i) for i in range(100)))
                async def ping(incoming, outgoing):
                    await incoming.put({"type": "websocket.receive", "text": "ping"})
                    while True:
                        msg = await asyncio.wait_for(outgoing.get(), 5)
                        if msg.get("text") == '{"type":"pong"}':
                            return
                await asyncio.gather(*(ping(i, o) for i, o, _ in sockets))
            finally:
                for incoming, _, _ in sockets:
                    await incoming.put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.gather(*(task for _, _, task in sockets))
        self.assertEqual(flood_guard._ws_total, before)
        self.assertEqual(load.gauges["ws_admitted"], 0)
        self.assertEqual(load.gauges["ws_connections"], 0)
        self.assertNotIn(987654, app.manager.active_connections)

    async def test_message_violation_and_release(self):
        ticket, _, _ = ws_guard.admit("thread", "192.0.2.240", "testtoken12345678", 987654321)
        self.assertIsNotNone(ticket)
        try:
            verdicts = [ticket.on_message(4) for _ in range(30)]
            self.assertIn("drop", verdicts)
            self.assertIn("close", verdicts)
        finally:
            ticket.release()
            ticket.release()

    async def test_websocket_flood_does_not_block_second_client(self):
        who = {"id": "g:test", "guest": True, "guest_id": "test", "username": "guest"}
        async def connect(i):
            path = "/ws/thread/987655"
            scope = {"type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
                     "scheme": "ws", "path": path, "raw_path": path.encode(), "query_string": b"",
                     "headers": [(b"cookie", ("user_bbs_token=floodtoken%08d" % i).encode())],
                     "client": ("192.0.2.%d" % i, 1234), "server": ("test", 80), "subprotocols": []}
            incoming, outgoing = asyncio.Queue(), asyncio.Queue()
            await incoming.put({"type": "websocket.connect"})
            task = asyncio.create_task(app.app(scope, incoming.get, outgoing.put))
            self.assertEqual((await asyncio.wait_for(outgoing.get(), 5))["type"], "websocket.accept")
            return incoming, outgoing, task
        with patch.object(app, "ws_is_banned", AsyncMock(return_value=False)), \
             patch.object(app, "_thread_ws_identity", AsyncMock(return_value=who)):
            a = await connect(201)
            b = await connect(202)
            try:
                for _ in range(1000):
                    a[0].put_nowait({"type": "websocket.receive", "text": "ping"})
                await b[0].put({"type": "websocket.receive", "text": "ping"})
                async def wait_pong():
                    while (await b[1].get()).get("text") != '{"type":"pong"}':
                        pass
                await asyncio.wait_for(wait_pong(), 5)
                await asyncio.wait_for(a[2], 5)
            finally:
                await b[0].put({"type": "websocket.disconnect", "code": 1000})
                await asyncio.gather(a[2], b[2], return_exceptions=True)
        self.assertEqual(load.gauges["ws_connections"], 0)
        self.assertEqual(load.gauges["ws_admitted"], 0)
