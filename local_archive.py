"""Local archive backend. Files are published before the SQLite deletion commits."""
import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile


def archive_root():
    root = Path(os.environ["TALKCH_ARCHIVE_DIR"]).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("archive directory missing")
    if Path("/data") in root.parents and not os.path.ismount("/data"):
        raise RuntimeError("data filesystem not mounted")
    return root


def read_local(thread_id):
    path = archive_root() / f"thread_{int(thread_id)}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def publish(root, tid, payload):
    """Never replace an existing archive with different content."""
    dest = root / f"thread_{int(tid)}.json"
    if dest.exists():
        previous = json.loads(dest.read_text(encoding="utf-8"))
        if any(previous.get(k) != payload[k] for k in ("thread", "replies")):
            raise RuntimeError("conflicting archive exists")
        return previous["archived_at"]
    fd, name = tempfile.mkstemp(prefix=".archive-", dir=root)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.link(name, dest)
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.unlink(name)
    return payload["archived_at"]


async def archive_local(conn, write_lock, finish_on_cancel, pinned_ids, publisher=None):
    root = None if publisher else archive_root()
    days = int(os.environ.get("ARCHIVE_AFTER_DAYS", "30") or 30)
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
    async def rows(sql, args=()):
        cursor = await conn.execute(sql, args)
        try:
            return [dict(row) for row in await cursor.fetchall()]
        finally:
            await cursor.close()

    async def write(sql, args=()):
        cursor = await conn.execute(sql, args)
        await cursor.close()

    # Read candidate IDs, then recheck activity inside each write transaction.
    async with write_lock:
        candidates = await rows("SELECT id FROM threads")
    archived, errors = [], []
    for candidate in candidates:
        tid = candidate["id"]
        if tid in pinned_ids:
            continue
        try:
            async with write_lock:
                cursor = await conn.execute("BEGIN IMMEDIATE")
                await cursor.close()
                existing = await rows("SELECT thread_id FROM archived_threads_index WHERE thread_id = ?", (tid,))
                if existing:
                    raise RuntimeError("archive index already exists")
                threads = await rows("SELECT * FROM threads WHERE id = ?", (tid,))
                if not threads:
                    continue
                thread = threads[0]
                latest = await rows("SELECT date FROM replies WHERE thread_id = ? ORDER BY id DESC LIMIT 1", (tid,))
                activity = latest[0]["date"] if latest else thread.get("created_at")
                if not activity or activity > cutoff:
                    continue
                replies = await rows("SELECT * FROM replies WHERE thread_id = ? ORDER BY id ASC", (tid,))
                payload = {"thread": thread, "replies": replies, "archived_at": datetime.utcnow().isoformat()}
                # Finish the filesystem operation before releasing the DB lock on cancellation.
                from reply_ranking import installed, record_source
                if await installed(conn):
                    await record_source(conn, tid, replies)
                stamp = await finish_on_cancel(asyncio.to_thread(publisher or publish, root, tid, payload))
                await write("DELETE FROM replies WHERE thread_id = ?", (tid,))
                await write("DELETE FROM threads WHERE id = ?", (tid,))
                await write(
                    "INSERT OR REPLACE INTO archived_threads_index (thread_id, title, reply_count, archived_at) VALUES (?, ?, ?, ?)",
                    (tid, thread.get("title", "(無題)"), len(replies), stamp))
                await conn.commit()
                archived.append(tid)
        except Exception:
            errors.append({"thread_id": tid, "error": "local archive failed"})
    return {"archived_count": len(archived), "archived_thread_ids": archived, "errors": errors}
