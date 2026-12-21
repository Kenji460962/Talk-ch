"""Single-worker admission, resource sampling and SQLite limits."""
import asyncio
import contextvars
import logging
import os
import time
from collections import Counter, OrderedDict
from contextlib import asynccontextmanager

import psutil
import security_guard

log = logging.getLogger(__name__)


def number(name, default, low, high):
    try:
        value = type(default)(os.environ.get(name, default))
        return max(low, min(high, value))
    except (TypeError, ValueError, OverflowError):
        return default


DB_WAIT = number("DB_WAIT_SECONDS", 0.75, 0.05, 10.0)
DB_QUERY = number("DB_QUERY_SECONDS", 1.5, 0.1, 30.0)
DB_TRANSACTION = number("DB_TRANSACTION_SECONDS", 5.0, 0.5, 60.0)
DB_WAITERS = number("DB_MAX_WAITERS", 64, 1, 1000)
metrics = Counter()
gauges = Counter()
pressure = False
sample = {}
_db_identity = contextvars.ContextVar("db_identity", default=None)
_reader_slots = {}


class DatabaseBusy(Exception):
    pass


class DBIdentityMiddleware:
    """Set a per-request identity after the signed session has been decoded."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        member = (scope.get("session") or {}).get("member_id")
        token = security_guard._cookie(scope, b"user_bbs_token")
        if member is not None:
            identity = ("member", member)
        elif security_guard.valid_token(token):
            identity = ("token", token)
        else:
            identity = ("ip", security_guard.ip_key(security_guard._client_ip(scope)))
        reset = _db_identity.set(identity)
        try:
            await self.app(scope, receive, send)
        finally:
            _db_identity.reset(reset)


@asynccontextmanager
async def reader_identity_slot():
    """Allow at most one concurrent pooled read per request identity."""
    identity = _db_identity.get()
    if identity is None:
        yield
        return
    entry = _reader_slots.get(identity)
    if entry is None:
        entry = [asyncio.Lock(), 0]
        _reader_slots[identity] = entry
    lock = entry[0]
    waiting = lock.locked()
    if waiting and gauges["reader_identity_waiters"] >= DB_WAITERS:
        metrics["db_identity_rejected"] += 1
        raise DatabaseBusy()
    entry[1] += 1
    if waiting:
        gauges["reader_identity_waiters"] += 1
    acquired = False
    try:
        try:
            async with asyncio.timeout(DB_WAIT):
                await lock.acquire()
                acquired = True
        except TimeoutError:
            metrics["db_identity_timeout"] += 1
            raise DatabaseBusy() from None
        finally:
            if waiting:
                gauges["reader_identity_waiters"] -= 1
        yield
    finally:
        if acquired:
            lock.release()
        entry[1] -= 1
        if not entry[1]:
            _reader_slots.pop(identity, None)


class BoundedLock:
    """An asyncio lock with a bounded number of waiters and acquisition time."""
    def __init__(self, capacity=1):
        self.lock = asyncio.Semaphore(capacity)
        self.waiters = 0

    async def __aenter__(self):
        if self.lock.locked() and self.waiters >= DB_WAITERS:
            metrics["db_wait_rejected"] += 1
            raise DatabaseBusy()
        self.waiters += 1
        started = time.monotonic()
        try:
            async with asyncio.timeout(DB_WAIT):
                await self.lock.acquire()
        except TimeoutError:
            metrics["db_wait_timeout"] += 1
            raise DatabaseBusy() from None
        finally:
            self.waiters -= 1
            metrics["db_wait_us"] += int((time.monotonic() - started) * 1e6)
        return self

    async def __aexit__(self, *exc):
        self.lock.release()


async def borrow_reader(pool):
    # Bound both the number of waiting callers and their waiting time.
    if pool.empty() and gauges["reader_waiters"] >= DB_WAITERS:
        metrics["db_wait_rejected"] += 1
        raise DatabaseBusy()
    gauges["reader_waiters"] += 1
    started = time.monotonic()
    try:
        async with asyncio.timeout(DB_WAIT):
            return await pool.get()
    except TimeoutError:
        metrics["db_wait_timeout"] += 1
        raise DatabaseBusy() from None
    finally:
        gauges["reader_waiters"] -= 1
        metrics["db_wait_us"] += int((time.monotonic() - started) * 1e6)


async def finish_on_cancel(awaitable):
    """Wait for submitted work before propagating cancellation to its owner."""
    task = asyncio.create_task(awaitable)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


async def run_sql(conn, operation):
    """Keep a connection owned until its SQLite thread has finished, even on cancellation."""
    async def run():
        started = time.monotonic()
        deadline = started + DB_QUERY
        await conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        try:
            return await operation()
        finally:
            await conn.set_progress_handler(None, 0)
            elapsed = time.monotonic() - started
            metrics["db_queries"] += 1
            metrics["db_time_us"] += int(elapsed * 1e6)
            if elapsed >= 0.1:
                metrics["db_slow"] += 1
            if time.monotonic() >= deadline:
                metrics["db_deadline"] += 1
    return await finish_on_cancel(run())


class Bucket:
    def __init__(self, rate, burst):
        self.rate, self.burst = rate, burst
        self.tokens = float(burst)
        self.at = time.monotonic()
        self.active = 0

    def take(self, cost=1):
        now = time.monotonic()
        self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now
        if self.tokens < cost:
            return False
        self.tokens -= cost
        return True


WS_TOTAL = number("WS_TOTAL_LIMIT", 600, 10, 2000)
ws_messages = Bucket(number("WS_MESSAGE_RATE", 150, 1, 5000),
                     number("WS_MESSAGE_BURST", 300, 1, 10000))
ws_pings = Bucket(number("WS_PING_RATE", 1000, 1, 10000),
                  number("WS_PING_BURST", 1200, 1, 20000))
WS_ID_RATE = number("WS_ID_RATE", 2.0, 0.1, 100.0)
WS_ID_BURST = number("WS_ID_BURST", 6, 1, 500)
WS_ID_MAX = number("WS_ID_MAX", 20000, 100, 100000)
_ws_id_buckets = OrderedDict()


def allow_ws_message(ticket, lightweight=False):
    """Limit each identity before consuming the process-wide budget."""
    now = time.monotonic()
    identity = ticket.keys[0] if ticket.keys else ("ip", ticket.ipk)
    key = (identity, lightweight)
    bucket = _ws_id_buckets.get(key)
    if bucket is None:
        # An idle bucket is safe to discard once it would be fully refilled.
        idle = max(60.0, WS_ID_BURST / WS_ID_RATE)
        if len(_ws_id_buckets) >= WS_ID_MAX:
            while _ws_id_buckets:
                oldest, candidate = next(iter(_ws_id_buckets.items()))
                if now - candidate.at < idle:
                    break
                del _ws_id_buckets[oldest]
            if len(_ws_id_buckets) >= WS_ID_MAX:
                metrics["ws_identity_capacity"] += 1
                return False
        bucket = Bucket(WS_ID_RATE, WS_ID_BURST)
        _ws_id_buckets[key] = bucket
    allowed = bucket.take()
    _ws_id_buckets.move_to_end(key)
    if not allowed:
        metrics["ws_identity_dropped"] += 1
        return False
    if not (ws_pings if lightweight else ws_messages).take():
        metrics["ws_message_dropped"] += 1
        return False
    return True


# rate/s, burst, maximum in flight. These are process-wide work budgets.
POLICIES = {
    "login": (2, 6, 3),
    "chat_list": (5, 10, 4),
    "replies": (30, 60, 12),
    "dm_read": (15, 30, 8),
    "dm_write": (6, 12, 3),
    "post": (8, 16, 4),
    "write": (12, 24, 6),
    "other": (100, 150, 64),
}

# Per-client budgets run before the shared route budget.
HTTP_ID_POLICIES = {
    "login": (1, 3), "chat_list": (2, 4), "replies": (5, 10),
    "dm_read": (4, 8), "dm_write": (2, 4), "post": (2, 4),
    "write": (3, 6), "other": (10, 20),
}
HTTP_ID_MAX = number("HTTP_ID_MAX", 30000, 100, 100000)
HTTP_ID_SCALE = number("HTTP_ID_SCALE", 1.0, 0.1, 10.0)


class ClientBudgets:
    def __init__(self):
        self.buckets = OrderedDict()

    def allow(self, scope, route):
        token = security_guard._cookie(scope, b"user_bbs_token")
        if security_guard.valid_token(token):
            identity = ("token", token)
            scale = 1.0
        else:
            identity = ("ip", security_guard.ip_key(security_guard._client_ip(scope)))
            # Shared networks need more room for first-time visitors.
            scale = 3.0
        key = (route, identity)
        bucket = self.buckets.get(key)
        rate, burst = HTTP_ID_POLICIES[route]
        rate *= HTTP_ID_SCALE * scale
        burst = max(1, burst * HTTP_ID_SCALE * scale)
        if bucket is None:
            now = time.monotonic()
            if len(self.buckets) >= HTTP_ID_MAX:
                while self.buckets:
                    oldest, candidate = next(iter(self.buckets.items()))
                    if now - candidate.at < 600:
                        break
                    del self.buckets[oldest]
                if len(self.buckets) >= HTTP_ID_MAX:
                    return False
            bucket = Bucket(rate, burst)
            self.buckets[key] = bucket
        allowed = bucket.take()
        self.buckets.move_to_end(key)
        return allowed


def classify(method, path):
    if method == "POST" and path in ("/login", "/login_secret_8823"):
        return "login"
    if method == "GET" and path == "/api/chat/list":
        return "chat_list"
    if method == "GET" and path.startswith("/thread/") and path.endswith("/get_new_replies"):
        return "replies"
    if method == "GET" and (path.startswith("/api/chat/") or
                            (path.startswith(("/api/dm/", "/api/groups/")) and path.endswith("/poll"))):
        return "dm_read"
    if method == "POST" and path.startswith(("/api/dm/", "/api/groups/")) and path.endswith("/send"):
        return "dm_write"
    if method == "POST" and (path == "/create_thread" or
                             (path.startswith("/thread/") and path.count("/") == 2)):
        return "post"
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        return "write"
    return "other"


class WorkLimitMiddleware:
    def __init__(self, app):
        self.app = app
        self.buckets = {key: Bucket(*values[:2]) for key, values in POLICIES.items()}
        self.clients = ClientBudgets()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            cap = WS_TOTAL // 2 if pressure else WS_TOTAL
            if gauges["ws_admitted"] >= cap:
                metrics["ws_rejected"] += 1
                return await send({"type": "websocket.close", "code": 1013})
            gauges["ws_admitted"] += 1
            try:
                return await self.app(scope, receive, send)
            finally:
                gauges["ws_admitted"] -= 1
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        if scope["path"].startswith("/static/"):
            return await self.app(scope, receive, send)
        key = classify(scope["method"], scope["path"])
        bucket = self.buckets[key]
        # Under sustained resource pressure retain capacity for cheap reads.
        limit = POLICIES[key][2]
        if pressure:
            limit = max(1, limit // 2)
        if not self.clients.allow(scope, key) or bucket.active >= limit or not bucket.take():
            metrics["rejected_" + key] += 1
            body = b'{"success":false,"error":"Service busy"}'
            await send({"type": "http.response.start", "status": 503, "headers": [
                (b"content-type", b"application/json"), (b"retry-after", b"2"),
                (b"cache-control", b"no-store")]})
            return await send({"type": "http.response.body", "body": body})
        bucket.active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            bucket.active -= 1


async def monitor():
    global pressure, sample
    process = psutil.Process()
    psutil.cpu_percent(None)
    high = low = 0
    previous_deadlines = metrics["db_deadline"]
    while True:
        await asyncio.sleep(2)
        try:
            mem = psutil.virtual_memory()
            cpu = psutil.cpu_percent(None)
            rss = process.memory_info().rss
            sample = {"cpu_percent": cpu, "memory_available": mem.available,
                      "memory_percent": mem.percent, "process_rss": rss}
            try:
                with open("/sys/fs/cgroup/memory.current") as f:
                    current = int(f.read())
                with open("/sys/fs/cgroup/memory.max") as f:
                    maximum = f.read().strip()
                if maximum != "max":
                    sample["cgroup_memory_percent"] = current / int(maximum) * 100
            except (OSError, ValueError, ZeroDivisionError):
                pass
            deadlines = metrics["db_deadline"]
            db_stressed = deadlines - previous_deadlines >= 3
            previous_deadlines = deadlines
            if (cpu >= 95 or mem.percent >= 92 or sample.get("cgroup_memory_percent", 0) >= 92
                    or rss >= 2 * 1024**3 or db_stressed
                    or gauges["ws_queue_bytes"] >= 24 * 1024**2):
                high += 1
                low = 0
            else:
                low += 1
                high = 0
            if high >= 3 and not pressure:
                pressure = True
                log.warning("Resource pressure: %s", sample)
            elif low >= 3 and pressure:
                pressure = False
                log.info("Resource pressure cleared")
        except (OSError, psutil.Error):
            log.exception("Resource sampling failed")


def snapshot():
    return {"pressure": pressure, "resources": dict(sample),
            "counters": dict(metrics), "gauges": dict(gauges)}


def parse_after_id(raw):
    if raw is None:
        return 0
    if not raw or len(raw) > 19 or not raw.isascii() or not raw.isdecimal():
        raise ValueError("invalid cursor")
    value = int(raw)
    if value > 9223372036854775807:
        raise ValueError("invalid cursor")
    return value
