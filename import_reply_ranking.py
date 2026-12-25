"""Explicit offline administration of derived ranking tables only."""
import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
from reply_ranking import SCHEMA, archive_row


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
