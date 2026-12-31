"""公式雑談スレッドの年度更新(毎年 1/1 00:00 JST)。

現在の「【公式】雑談 {前年}」(ID 1)を空き番号へ移し、「【公式】雑談 {今年}」を ID 1 で作る。
全体が1つのトランザクション。実行済みの年度は official_thread_rotations に残るので、
何度呼んでも二重実行されない。想定と違う状態を見つけたら何も変更せずに止まる。

本番DBを変更せずに予行演習する場合(DBのコピーに対して実行する):
    python official_thread.py --db /var/www/app_database.db --year 2027
"""
import argparse
import asyncio
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
OFFICIAL_ID = 1
FIRST_YEAR = 2027                  # 最初に更新する年度
# 本番の題名は「雑談」と年の間が全角スペース。半角も認め、新しい題名は旧版の表記に合わせる
_TITLE_RE = re.compile(r"【公式】雑談([ \u3000])(\d{4})")
# thread_id 列を持っていてよいテーブル。これ以外が見つかったら、孤立を防ぐため中止する。
_KNOWN_TABLES = {"replies", "thread_favorites", "page_views", "archived_threads_index"}
_CHECK_INTERVAL = 300              # 秒。時計のずれ・停止からの復帰に備えた最長の待ち時間
_RETRY_INTERVAL = 60


class RotationAbort(Exception):
    """想定外の状態。何も変更していない。"""


def title_for(year: int, space: str = "\u3000") -> str:
    return f"【公式】雑談{space}{year}"


def now_jst() -> datetime:
    return datetime.now(JST)


def seconds_until_next_year(now: datetime) -> float:
    return (datetime(now.year + 1, 1, 1, tzinfo=JST) - now).total_seconds()


# ---------------------------------------------------------------------
# DB 処理(同期。専用の接続を使うので、アプリ側の処理時間制限を受けない)
# ---------------------------------------------------------------------
def _connect(db_path):
    conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _tables(conn):
    return {r[0]: r[1] or "" for r in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table'")}


def _columns(conn, table):
    return [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]


def ensure_schema(db_path):
    conn = _connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS official_thread_rotations ("
            "year INTEGER PRIMARY KEY, old_thread_id INTEGER NOT NULL, "
            "new_thread_id INTEGER NOT NULL, moved_replies INTEGER NOT NULL, "
            "executed_at TEXT NOT NULL DEFAULT (datetime('now')))")
    finally:
        conn.close()


def read_rotations(db_path):
    """[(year, old_thread_id, new_thread_id)] を年度順で返す。"""
    conn = _connect(db_path)
    try:
        return conn.execute(
            "SELECT year, old_thread_id, new_thread_id FROM official_thread_rotations "
            "ORDER BY year").fetchall()
    finally:
        conn.close()


def _check_unknown_references(conn, tables):
    for name in tables:
        if name in _KNOWN_TABLES or name.startswith("sqlite_"):
            continue
        refs_threads = any(r[2].lower() == "threads"
                           for r in conn.execute(f'PRAGMA foreign_key_list("{name}")'))
        if refs_threads or "thread_id" in _columns(conn, name):
            raise RotationAbort(f"未対応のテーブルがスレッドIDを参照しています: {name}")


def _free_thread_id(conn, tables):
    """既存・削除済み・アーカイブ済みのどれとも衝突しない番号を返す。"""
    used = [conn.execute("SELECT MAX(id) FROM threads").fetchone()[0]]
    if "sqlite_sequence" in tables:
        row = conn.execute("SELECT MAX(seq) FROM sqlite_sequence WHERE name = 'threads'").fetchone()
        used.append(row[0])
    for name in ("replies", "thread_favorites", "archived_threads_index"):
        if name in tables:
            used.append(conn.execute(f"SELECT MAX(thread_id) FROM {name}").fetchone()[0])
    return max(int(v or 0) for v in used) + 1


def _rotate_in_transaction(conn, year):
    if conn.execute("SELECT 1 FROM official_thread_rotations WHERE year >= ?", [year]).fetchone():
        return None

    row = conn.execute("SELECT title FROM threads WHERE id = ?", [OFFICIAL_ID]).fetchone()
    if row is None:
        raise RotationAbort(f"ID {OFFICIAL_ID} のスレッドがありません")
    title = str(row[0])
    match = _TITLE_RE.fullmatch(title)
    if match and int(match.group(2)) == year:
        return None                      # すでに今年度版(手動で用意された場合など)
    last = conn.execute("SELECT MAX(year) FROM official_thread_rotations").fetchone()[0]
    old_year = int(match.group(2)) if match else None
    valid = old_year is not None and (
        old_year == last if last is not None else FIRST_YEAR - 1 <= old_year < year)
    if not valid:
        expected = title_for(last if last is not None else year - 1)
        raise RotationAbort(
            f"ID {OFFICIAL_ID} が想定外のスレッドです(期待: {expected} / 実際: {title!r})")

    tables = _tables(conn)
    _check_unknown_references(conn, tables)
    new_id = _free_thread_id(conn, tables)

    def count(thread_id):
        return conn.execute("SELECT COUNT(*) FROM replies WHERE thread_id = ?",
                            [thread_id]).fetchone()[0]

    moved = count(OFFICIAL_ID)

    # 外部キーがある環境でも、親子を順に書き換えられるよう検査をCOMMIT時まで遅らせる
    conn.execute("PRAGMA defer_foreign_keys=ON")
    conn.execute("UPDATE threads SET id = ? WHERE id = ?", [new_id, OFFICIAL_ID])
    # 参照側は thread_id だけを書き換える(レスの id / post_num はそのまま)
    conn.execute("UPDATE replies SET thread_id = ? WHERE thread_id = ?", [new_id, OFFICIAL_ID])
    if "thread_favorites" in tables:
        conn.execute("UPDATE thread_favorites SET thread_id = ? WHERE thread_id = ?",
                     [new_id, OFFICIAL_ID])
    if "page_views" in tables:
        conn.execute("UPDATE page_views SET thread_id = ?, path = ? WHERE thread_id = ?",
                     [new_id, f"/thread/{new_id}", OFFICIAL_ID])
    for name in ("reports", "mod_proposals"):
        if name in tables:
            conn.execute(
                f"UPDATE {name} SET target_id = ? WHERE target_type = 'thread' AND target_id = ?",
                [str(new_id), str(OFFICIAL_ID)])
    if "active_users" in tables:         # 在室は2分で消える一時情報。再読み込みで入り直す
        conn.execute("DELETE FROM active_users WHERE location = ?", [f"thread_{OFFICIAL_ID}"])

    if "AUTOINCREMENT" in tables["threads"].upper():
        # UPDATE では sqlite_sequence が進まないので、明示的に進める
        cur = conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'threads'",
                           [new_id])
        if cur.rowcount == 0:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('threads', ?)", [new_id])

    # スレ主・カテゴリ・タグは旧公式スレから引き継ぐ(レスは引き継がない)
    columns = _columns(conn, "threads")
    copied = [c for c in ("ip_address", "category", "user_id", "tags", "is_pinned") if c in columns]
    conn.execute(
        f"INSERT INTO threads ({', '.join(['id', 'title'] + copied)}) "
        f"SELECT {', '.join(['?', '?'] + copied)} FROM threads WHERE id = ?",
        [OFFICIAL_ID, title_for(year, match.group(1)), new_id])
    if "is_pinned" in columns:           # 固定表示は公式枠(ID 1)のもの。旧版には残さない
        conn.execute("UPDATE threads SET is_pinned = 0 WHERE id = ?", [new_id])
    if "created_at" in columns:
        conn.execute("UPDATE threads SET created_at = datetime('now') "
                     "WHERE id = ? AND created_at IS NULL", [OFFICIAL_ID])

    if count(new_id) != moved or count(OFFICIAL_ID) != 0:
        raise RotationAbort("レスの移動結果が一致しません")

    conn.execute(
        "INSERT INTO official_thread_rotations (year, old_thread_id, new_thread_id, moved_replies) "
        "VALUES (?, ?, ?, ?)", [year, new_id, OFFICIAL_ID, moved])
    return {"year": year, "old_thread_id": new_id, "new_thread_id": OFFICIAL_ID,
            "moved_replies": moved}


def rotate(db_path, year):
    """year 年度版へ更新する。更新したら結果の dict、不要なら None。"""
    if year < FIRST_YEAR:
        return None
    conn = _connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = _rotate_in_transaction(conn, year)
            conn.execute("COMMIT")
            return result
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


# ---------------------------------------------------------------------
# アプリ内スケジューラ
# ---------------------------------------------------------------------
_db_path = None
_lock = None
_on_rotated = None
_finish = None
_generations: dict = {}     # thread_id -> 年度(文字列)。ID が別のスレに変わったことの検出用
_protected: set = set()     # 移動済みの旧公式スレ(自動アーカイブしない)
_last_error = None


def init(db_path, db_lock, on_rotated, finish_on_cancel):
    global _db_path, _lock, _on_rotated, _finish, _last_error
    _db_path, _lock, _on_rotated, _finish = db_path, db_lock, on_rotated, finish_on_cancel
    _last_error = None
    _generations.clear()
    _protected.clear()


def generation(thread_id: int) -> str:
    return _generations.get(thread_id, "")


def protected_thread_ids():
    return sorted(_protected)


def _apply(rows):
    """DBの実行記録をメモリへ反映し、中身が入れ替わったスレIDを返す。"""
    changed = set()
    for year, old_id, new_id in rows:
        _protected.add(old_id)
        if _generations.get(new_id) != str(year):
            _generations[new_id] = str(year)
            changed.add(new_id)
    return changed


async def load_state():
    """起動時用: テーブルを用意して、過去の実行記録を読み込む。"""
    async with _lock:
        await _finish(asyncio.to_thread(ensure_schema, _db_path))
        _apply(await asyncio.to_thread(read_rotations, _db_path))


async def run_once(now=None) -> bool:
    """必要なら更新する。失敗して再試行すべきときは False。"""
    global _last_error
    year = (now or now_jst()).astimezone(JST).year
    try:
        async with _lock:        # アプリの書き込みを止めて実行する
            result = await _finish(asyncio.to_thread(rotate, _db_path, year))
            changed = _apply(await asyncio.to_thread(read_rotations, _db_path))
        _last_error = None
        if result:
            print(f"[公式スレ更新] 成功: {result}")
        for thread_id in changed:
            await _on_rotated(thread_id)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as e:
        message = f"{type(e).__name__}: {e}"
        if message != _last_error:      # 同じ理由はログに1回だけ
            _last_error = message
            print(f"[公式スレ更新] 中止(変更なし・{year}年度): {message}")
        return False


async def loop():
    while True:
        ok = await run_once()
        wait = min(_CHECK_INTERVAL, seconds_until_next_year(now_jst()) + 0.05)
        await asyncio.sleep(wait if ok else min(wait, _RETRY_INTERVAL))


# ---------------------------------------------------------------------
# 予行演習(コピーに対して実行。指定したDBは読み取り専用で開く)
# ---------------------------------------------------------------------
def rehearse(db_path, year):
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "rehearsal.db")
        source = sqlite3.connect(f"file:{os.path.abspath(db_path)}?mode=ro", uri=True)
        target = sqlite3.connect(copy)
        try:
            source.backup(target)
        finally:
            source.close()
            target.close()
        ensure_schema(copy)
        return rotate(copy, year)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="年度更新の予行演習(元のDBは変更しない)")
    parser.add_argument("--db", required=True)
    parser.add_argument("--year", type=int, default=FIRST_YEAR)
    args = parser.parse_args()
    try:
        outcome = rehearse(args.db, args.year)
    except RotationAbort as e:
        raise SystemExit(f"NG: {e}")
    print(f"OK: {outcome}" if outcome else "OK: 更新は不要です")
