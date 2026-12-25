"""Reply ranking queries and archive ledger. No production initialization on import."""
from datetime import datetime, timedelta, timezone
import re
import sqlite3

JST = timezone(timedelta(hours=9))
UTC = timezone.utc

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
            parsed = parsed.replace(tzinfo=UTC)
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


async def installed(conn):
    cur = await conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='reply_rank_archive'")
    try:
        return bool(await cur.fetchall())
    finally:
        await cur.close()


_SECOND_DATE = """(CASE WHEN substr(r.date,20,1)='.' THEN substr(r.date,1,19) ||
    CASE WHEN substr(r.date,-1)='Z' THEN 'Z'
         WHEN substr(r.date,-6,1) IN ('+','-') THEN substr(r.date,-6) ELSE '' END
    ELSE r.date END)"""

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
    condition = "" if start is None else " WHERE posted_at >= ? AND posted_at < ?"
    params = [] if start is None else [start, end]
    sql = """
    WITH source AS (
      """ + LIVE + """
      UNION ALL
      SELECT a.reply_id, a.poster_public_id, a.posted_at FROM reply_rank_archive a
      WHERE NOT EXISTS (SELECT 1 FROM replies r WHERE r.id = a.reply_id)
    ), counts AS (
      SELECT poster, count(*) AS n FROM source
    """ + condition + """
      GROUP BY poster
    ), ranked AS (
      SELECT poster, n, RANK() OVER (ORDER BY n DESC) AS position FROM counts
    )
    SELECT ranked.poster, ranked.n, ranked.position, u.username, u.icon_path
    FROM ranked LEFT JOIN users u ON u.public_id = ranked.poster
    ORDER BY ranked.position, ranked.poster
    """
    return sql, params


def public_row(row):
    return {"rank": row["position"], "username": row["username"] or "退会済みユーザー",
            "icon_path": row["icon_path"] or "", "reply_count": row["n"]}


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
import os
from pathlib import Path

def connect(path):
    path = Path(path).resolve(strict=True)
    return sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)


def initialize(db):
    db.executescript(SCHEMA)
    db.execute("INSERT OR IGNORE INTO reply_rank_state VALUES ('ready', '0')")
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
        source = db.execute("SELECT reply_count FROM reply_rank_sources WHERE thread_id=?", (tid,)).fetchone()
        previous = {tuple(r) for r in db.execute(
            "SELECT reply_id, poster_public_id, posted_at FROM reply_rank_archive WHERE thread_id=?", (tid,))}
        if source and previous != set(valid):
            raise ValueError("conflicting archive contents")
        for row in valid:
            old = db.execute("SELECT poster_public_id, posted_at, thread_id FROM reply_rank_archive WHERE reply_id=?", (row[0],)).fetchone()
            if old and tuple(old) != (*row[1:], tid):
                raise ValueError("conflicting reply ID")
        db.execute("DELETE FROM reply_rank_archive WHERE thread_id=?", (tid,))
        db.executemany("INSERT INTO reply_rank_archive(reply_id, poster_public_id, posted_at, thread_id) VALUES (?, ?, ?, ?)", [(*r, tid) for r in valid])
        db.execute("INSERT OR REPLACE INTO reply_rank_sources VALUES (?, ?)", (tid, len(replies)))
    return len(replies) - len(valid)


def missing_sources(db):
    return db.execute("""
        SELECT a.thread_id FROM archived_threads_index a
        LEFT JOIN reply_rank_sources s ON s.thread_id=a.thread_id
        WHERE s.thread_id IS NULL OR s.reply_count <> a.reply_count
        ORDER BY a.thread_id
    """).fetchall()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True, help="existing SQLite path; writes derived tables only")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    imp = sub.add_parser("import")
    imp.add_argument("--local", action="append", default=[], help="archive directory, repeatable")
    imp.add_argument("--r2", action="store_true", help="read R2 archive/ using existing R2 environment")
    sub.add_parser("check")
    sub.add_parser("mark-ready", help="explicitly attest that all sources were audited")
    args = p.parse_args()
    db = connect(args.db)
    try:
        if args.command == "init":
            initialize(db)
        elif args.command == "import":
            if not args.local and not args.r2:
                p.error("provide --local or --r2")
            db.execute("UPDATE reply_rank_state SET value='0' WHERE name='ready'")
            db.commit()
            skipped = 0
            def ingest(tid, raw):
                nonlocal skipped
                skipped += import_payload(db, tid, json.loads(raw))
            for directory in args.local:
                if not Path(directory).is_dir():
                    raise ValueError("archive directory missing")
                for path in sorted(Path(directory).glob("thread_*.json")):
                    match = re.fullmatch(r"thread_(\d+)\.json", path.name)
                    if match:
                        ingest(int(match[1]), path.read_text(encoding="utf-8"))
            if args.r2:
                import boto3
                client = boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT"],
                                      aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
                                      aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"])
                bucket = os.environ.get("R2_BUCKET_NAME", "bbs-images")
                for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="archive/"):
                    for obj in page.get("Contents", []):
                        match = re.fullmatch(r"archive/thread_(\d+)\.json", obj["Key"])
                        if match:
                            body = client.get_object(Bucket=bucket, Key=obj["Key"])["Body"]
                            try:
                                ingest(int(match[1]), body.read())
                            finally:
                                body.close()
            print("excluded invalid or ineligible replies:", skipped)
        else:
            missing = missing_sources(db)
            print("uncovered index entries:", len(missing))
            if args.command == "mark-ready":
                if missing:
                    raise RuntimeError("archive coverage incomplete")
                with db:
                    db.execute("INSERT OR REPLACE INTO reply_rank_state VALUES ('ready','1')")
                print("ranking ready")
    finally:
        db.close()


if __name__ == "__main__":
    main()
