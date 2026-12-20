"""Single-worker admission, resource sampling and SQLite limits."""
import asyncio
import logging
import os
import time
from collections import Counter

import psutil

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


class DatabaseBusy(Exception):
    pass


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
ws_messages = Bucket(150, 300)


def allow_ws_message():
    if ws_messages.take():
        return True
    metrics["ws_message_dropped"] += 1
    return False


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
        if bucket.active >= limit or not bucket.take():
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
