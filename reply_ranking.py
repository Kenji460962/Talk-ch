"""Reply ranking queries and archive ledger. No production initialization on import."""
from datetime import datetime, timedelta, timezone
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

JST = timezone(timedelta(hours=9))
UTC = timezone.utc

_SECOND_DATE = """(CASE
    WHEN substr(r.date,20,1)='.' THEN substr(r.date,1,19) ||
        CASE WHEN substr(r.date,-1)='Z' THEN 'Z'
             WHEN substr(r.date,-6,1) IN ('+','-') THEN substr(r.date,-6)
             ELSE '+09:00' END
    WHEN substr(r.date,-1)='Z' OR substr(r.date,-6,1) IN ('+','-') THEN r.date
    ELSE r.date || '+09:00'
END)"""
_INDEX_DATE = _SECOND_DATE.replace("r.date", "date")

SCHEMA = """
CREATE TABLE IF NOT EXISTS reply_rank_archive (
    reply_id INTEGER PRIMARY KEY,
    thread_id INTEGER NOT NULL,
    poster_public_id TEXT NOT NULL,
    posted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reply_rank_archive_thread ON reply_rank_archive(thread_id);
CREATE INDEX IF NOT EXISTS idx_reply_rank_archive_time
    ON reply_rank_archive(posted_at, poster_public_id);
CREATE TABLE IF NOT EXISTS reply_rank_state (
    name TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reply_rank_sources (
    thread_id INTEGER PRIMARY KEY, reply_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reply_rank_local_sources (
    thread_id INTEGER PRIMARY KEY, reply_count INTEGER NOT NULL
);
""" + f"""
CREATE INDEX IF NOT EXISTS idx_replies_rank_time
    ON replies(CAST(strftime('%s', {_INDEX_DATE}) AS INTEGER), poster_public_id);
"""


def bounds(period, now=None):
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("aware datetime required")
    local = now.astimezone(JST)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "all":
        return None, None
    if period == "week":
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=7)
    elif period == "month":
        start = day.replace(day=1)
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
    else:
        raise ValueError("invalid period")
    return int(start.timestamp()), int(end.timestamp())


def archive_row(reply):
    """Return a minimal valid archive row, or None for unidentifiable/invalid posts."""
    rid = reply.get("id")
    poster = reply.get("poster_public_id")
    uid = reply.get("user_id")
    date = reply.get("date")
    if (type(rid) is not int or rid <= 0 or not isinstance(poster, str) or not poster.strip()
            or uid in (None, "", "???", "STAFF")
            or reply.get("content") == "内容を送信取り消しされました。"
            or not isinstance(date, str) or not re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d", date)):
        return None
    try:
        parsed = datetime.fromisoformat(date.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            # Talk-ch stores replies as naive JST wall-clock timestamps.
            parsed = parsed.replace(tzinfo=JST)
        return rid, poster, int(parsed.timestamp())
    except (ValueError, OverflowError, OSError):
        return None


async def record_archive(conn, thread_id, replies):
    """Called inside the archive's existing write transaction, before deletion."""
    rows = [row for r in replies if (row := archive_row(r)) is not None]
    hidden = set()
    for offset in range(0, len(rows), 400):
        batch = rows[offset:offset + 400]
        marks = ",".join("?" for _ in batch)
        cur = await conn.execute("SELECT reply_id FROM hidden_replies WHERE reply_id IN (" + marks + ")", [r[0] for r in batch])
        try:
            hidden.update(r[0] for r in await cur.fetchall())
        finally:
            await cur.close()
    rows = [r for r in rows if r[0] not in hidden]
    for offset in range(0, len(rows), 400):
        batch = rows[offset:offset + 400]
        placeholders = ",".join("?" for _ in batch)
        cur = await conn.execute("SELECT reply_id, poster_public_id, posted_at, thread_id FROM reply_rank_archive WHERE reply_id IN (" + placeholders + ")", [r[0] for r in batch])
        try:
            old = {r[0]: tuple(r)[1:] for r in await cur.fetchall()}
        finally:
            await cur.close()
        if any(r[0] in old and old[r[0]] != (*r[1:], thread_id) for r in batch):
            raise ValueError("conflicting archived reply")
    if rows:
        cur = await conn.executemany(
            "INSERT OR IGNORE INTO reply_rank_archive(reply_id, poster_public_id, posted_at, thread_id) VALUES (?, ?, ?, ?)", [(*r, thread_id) for r in rows])
        await cur.close()


async def record_source(conn, thread_id, replies):
    await record_archive(conn, thread_id, replies)
    cur = await conn.execute("INSERT OR REPLACE INTO reply_rank_sources(thread_id, reply_count) VALUES (?, ?)",
                             (thread_id, len(replies)))
    await cur.close()
    cur = await conn.execute("INSERT OR REPLACE INTO reply_rank_local_sources(thread_id, reply_count) VALUES (?, ?)",
                             (thread_id, len(replies)))
    await cur.close()


async def installed(conn):
    cur = await conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_rank_archive'")
    try:
        return bool(await cur.fetchall())
    finally:
        await cur.close()


LIVE = """
 SELECT r.id AS reply_id, r.poster_public_id AS poster,
        CAST(strftime('%s', """ + _SECOND_DATE + """) AS INTEGER) AS posted_at
 FROM replies r
 WHERE r.poster_public_id IS NOT NULL AND trim(r.poster_public_id) <> ''
   AND r.user_id IS NOT NULL AND r.user_id NOT IN ('', '???', 'STAFF')
   AND coalesce(r.content, '') <> '内容を送信取り消しされました。'
   AND NOT EXISTS (SELECT 1 FROM hidden_replies h WHERE h.reply_id = r.id)
   AND length(r.date) >= 19 AND substr(r.date, 11, 1) IN (' ', 'T')
   AND date(substr(r.date, 1, 10), '+0 days') = substr(r.date, 1, 10)
   AND strftime('%s', r.date) IS NOT NULL
"""


def ranking_sql(period, now=None):
    start, end = bounds(period, now)
    live = LIVE
    archived = """SELECT a.reply_id, a.poster_public_id, a.posted_at FROM reply_rank_archive a
      JOIN reply_rank_local_sources s ON s.thread_id = a.thread_id
      WHERE NOT EXISTS (SELECT 1 FROM replies r WHERE r.id = a.reply_id)
        AND NOT EXISTS (SELECT 1 FROM hidden_replies h WHERE h.reply_id = a.reply_id)"""
    params = []
    if start is not None:
        live += """ AND CAST(strftime('%s', """ + _SECOND_DATE + ") AS INTEGER) >= ?"
        live += " AND CAST(strftime('%s', " + _SECOND_DATE + ") AS INTEGER) < ?"
        archived += " AND a.posted_at >= ? AND a.posted_at < ?"
        params = [start, end, start, end]
    sql = """
    WITH source AS (
      """ + live + """
      UNION ALL
      """ + archived + """
    ), counts AS (
      SELECT poster, count(*) AS n FROM source GROUP BY poster
    ), ranked AS (
      SELECT poster, n, RANK() OVER (ORDER BY n DESC) AS position FROM counts
    )
    SELECT ranked.poster, ranked.n, ranked.position, u.username, u.icon_path
    FROM ranked LEFT JOIN users u ON u.public_id = ranked.poster
    ORDER BY ranked.position, ranked.poster
    """
    return sql, params


def profile_lifetime_sql(public_id=None):
    """Rank users by the same live-reply count shown on their profile.

    This intentionally reads replies directly and does not require a ranking
    ledger backfill. The optional public_id adds the logged-in user's row even
    when their rank is outside the first 100 entries.
    """
    sql = """
    WITH counts AS (
      SELECT poster_public_id AS poster, COUNT(*) AS n
      FROM replies
      WHERE poster_public_id IS NOT NULL AND TRIM(poster_public_id) <> ''
      GROUP BY poster_public_id
    ), ranked AS (
      SELECT poster, n, RANK() OVER (ORDER BY n DESC) AS position
      FROM counts
    )
    SELECT ranked.poster, ranked.n, ranked.position, u.username, u.icon_path
    FROM ranked LEFT JOIN users u ON u.public_id = ranked.poster
    WHERE ranked.poster IN (
      SELECT poster FROM ranked
      ORDER BY position, poster LIMIT 100
    )
    """
    args = []
    if public_id:
        sql += " OR ranked.poster = ?"
        args.append(public_id)
    sql += " ORDER BY ranked.position, ranked.poster"
    return sql, args


def public_row(row):
    return {"rank": row["position"], "username": row["username"] or "退会済みユーザー",
            "icon_path": row["icon_path"] or "", "reply_count": row["n"],
            "profile_url": "/profile/" + quote(row["poster"], safe="") if row["username"] else None}


async def get_ranking(execute_query, period, public_id=None, include_identities=False):
    tables = await execute_query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_rank_state'")
    if not tables:
        raise RuntimeError("ranking not initialized")
    state = await execute_query("SELECT value FROM reply_rank_state WHERE name = 'ready'")
    if not state or state[0]["value"] != "1":
        raise RuntimeError("ranking import not ready")
    sql, params = ranking_sql(period)
    # One query computes rank over all users before limiting the visible results.
    rows = await execute_query("WITH allrows AS (" + sql + """
        ) SELECT * FROM allrows WHERE poster IN (
            SELECT poster FROM allrows WHERE position <= 100 ORDER BY position, poster LIMIT 100
        ) OR poster = ? ORDER BY position, poster""",
                               [*params, public_id])
    items = [public_row(r) for r in rows if r["position"] <= 100][:100]
    me = next((public_row(r) for r in rows if public_id and r["poster"] == public_id), None)
    result = {"success": True, "period": period, "items": items, "me": me}
    if include_identities:
        result["_identities"] = {r["poster"]: public_row(r) for r in rows[:100] if r["position"] <= 100}
    return result


# Offline archive import and administration. Importing this module performs no writes.
import argparse
import json

def connect(path):
    path = Path(path).resolve(strict=True)
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)


def initialize(db):
    had_archive = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_rank_archive'").fetchone()
    had_local_sources = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_rank_local_sources'").fetchone()
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO reply_rank_state VALUES ('ready', '0')")
    if had_archive and not had_local_sources:
        # Earlier ledger rows may come from a remote archive source. Re-import
        # local archives before enabling the local-only ranking source.
        db.execute("UPDATE reply_rank_state SET value='0' WHERE name='ready'")
    db.commit()


def import_payload(db, tid, payload):
    if not isinstance(payload, dict) or payload.get("thread", {}).get("id") != tid:
        raise ValueError("thread mismatch")
    replies = payload.get("replies")
    if not isinstance(replies, list):
        raise ValueError("invalid replies")
    if any(not isinstance(r, dict) or r.get("thread_id") != tid for r in replies):
        raise ValueError("reply thread mismatch")
    ids = [r.get("id") for r in replies]
    if any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid or duplicate reply IDs")
    valid = [row for r in replies if (row := archive_row(r)) is not None]
    hidden = {r[0] for r in db.execute(
        "SELECT h.reply_id FROM hidden_replies h JOIN replies r ON r.id=h.reply_id WHERE r.thread_id=?", (tid,))}
    # Archived replies may no longer exist in replies.
    for offset in range(0, len(ids), 400):
        batch = ids[offset:offset + 400]
        marks = ",".join("?" for _ in batch)
        if db.execute("SELECT 1 FROM replies WHERE id IN (" + marks + ") LIMIT 1", batch).fetchone():
            raise ValueError("live and archive overlap requires reconciliation")
        hidden.update(r[0] for r in db.execute("SELECT reply_id FROM hidden_replies WHERE reply_id IN (" + marks + ")", batch))
    valid = [r for r in valid if r[0] not in hidden]
    with db:
        expected = db.execute("SELECT reply_count FROM archived_threads_index WHERE thread_id=?", (tid,)).fetchone()
        if not expected or expected[0] != len(replies):
            raise ValueError("archive index missing or count mismatch")
        local_source = db.execute("SELECT reply_count FROM reply_rank_local_sources WHERE thread_id=?", (tid,)).fetchone()
        previous = {tuple(r) for r in db.execute(
            "SELECT reply_id, poster_public_id, posted_at FROM reply_rank_archive WHERE thread_id=?", (tid,))}
        if local_source and previous != set(valid):
            raise ValueError("conflicting archive contents")
        for row in valid:
            old = db.execute("SELECT poster_public_id, posted_at, thread_id FROM reply_rank_archive WHERE reply_id=?", (row[0],)).fetchone()
            if old and tuple(old) != (*row[1:], tid):
                raise ValueError("conflicting reply ID")
        db.execute("DELETE FROM reply_rank_archive WHERE thread_id=?", (tid,))
        db.executemany("INSERT INTO reply_rank_archive(reply_id, poster_public_id, posted_at, thread_id) VALUES (?, ?, ?, ?)", [(*r, tid) for r in valid])
        db.execute("INSERT OR REPLACE INTO reply_rank_sources VALUES (?, ?)", (tid, len(replies)))
        db.execute("INSERT OR REPLACE INTO reply_rank_local_sources VALUES (?, ?)", (tid, len(replies)))
    return len(replies) - len(valid)


def missing_sources(db, directories):
    """Check the caller-supplied local archive files only."""
    if not directories:
        raise ValueError("at least one local archive directory is required")
    missing = set()
    discovered = set()
    for directory in directories:
        root = Path(directory)
        if not root.is_dir():
            raise ValueError("local archive directory missing")
        for path in sorted(root.glob("thread_*.json")):
            match = re.fullmatch(r"thread_(\d+)\.json", path.name)
            if not match:
                continue
            tid = int(match[1])
            discovered.add(tid)
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                replies = payload.get("replies")
                if (payload.get("thread", {}).get("id") != tid or not isinstance(replies, list)
                        or any(not isinstance(r, dict) or r.get("thread_id") != tid for r in replies)):
                    missing.add(tid)
                    continue
            except (OSError, ValueError, AttributeError):
                missing.add(tid)
                continue
            source = db.execute("SELECT reply_count FROM reply_rank_local_sources WHERE thread_id=?", (tid,)).fetchone()
            ids = [r.get("id") for r in replies]
            if any(type(i) is not int or i <= 0 for i in ids) or len(set(ids)) != len(ids):
                missing.add(tid)
                continue
            hidden = set()
            for offset in range(0, len(ids), 400):
                batch = ids[offset:offset + 400]
                if batch:
                    marks = ",".join("?" for _ in batch)
                    hidden.update(r[0] for r in db.execute(
                        "SELECT reply_id FROM hidden_replies WHERE reply_id IN (" + marks + ")", batch))
            expected = {r for reply in replies if (r := archive_row(reply)) is not None and r[0] not in hidden}
            actual = {tuple(row) for row in db.execute(
                "SELECT reply_id, poster_public_id, posted_at FROM reply_rank_archive WHERE thread_id=?", (tid,))}
            if not source or source[0] != len(replies) or expected != actual:
                missing.add(tid)
    # archived_threads_index also contains legacy remote archives. Only rows
    # explicitly marked as locally sourced can be required to have a local file.
    locally_recorded = {row[0] for row in db.execute(
        "SELECT thread_id FROM reply_rank_local_sources")}
    missing.update(locally_recorded - discovered)
    return sorted(missing)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True, help="existing SQLite path; writes derived tables only")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    imp = sub.add_parser("import")
    imp.add_argument("--local", action="append", required=True, help="local archive directory, repeatable")
    check = sub.add_parser("check")
    check.add_argument("--local", action="append", required=True, help="local archive directory, repeatable")
    ready = sub.add_parser("mark-ready", help="explicitly attest that local sources were audited")
    ready.add_argument("--local", action="append", required=True, help="local archive directory, repeatable")
    args = p.parse_args()
    db = connect(args.db)
    try:
        if args.command == "init":
            initialize(db)
        elif args.command == "import":
            db.execute("UPDATE reply_rank_state SET value='0' WHERE name='ready'")
            db.commit()
            skipped = 0
            failed = 0
            def ingest(tid, raw):
                nonlocal skipped
                skipped += import_payload(db, tid, json.loads(raw))
            for directory in args.local:
                if not Path(directory).is_dir():
                    raise ValueError("archive directory missing")
                for path in sorted(Path(directory).glob("thread_*.json")):
                    match = re.fullmatch(r"thread_(\d+)\.json", path.name)
                    if match:
                        try:
                            ingest(int(match[1]), path.read_text(encoding="utf-8"))
                        except (OSError, UnicodeError, ValueError) as exc:
                            # Keep importing independent files. The later check
                            # still marks this source uncovered and blocks readiness.
                            failed += 1
                            print(f"failed archive file {path.name}: {type(exc).__name__}")
            print("excluded invalid or ineligible replies:", skipped)
            print("failed archive files:", failed)
            return 1 if failed else 0
        else:
            missing = missing_sources(db, args.local)
            print("uncovered local archive files:", len(missing))
            if args.command == "mark-ready":
                if missing:
                    raise RuntimeError("archive coverage incomplete")
                with db:
                    db.execute("INSERT OR REPLACE INTO reply_rank_state VALUES ('ready','1')")
                print("ranking ready")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
