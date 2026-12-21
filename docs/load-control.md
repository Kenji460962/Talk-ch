# 負荷制御と運用

Python 3.11 以上、SQLite WAL、Uvicorn 1 worker を前提とする。接続状態と処理予算はプロセス内で管理する。複数 worker に増やす場合は共有の制御基盤が必要になる。

## 動作

- 新着返信は `id > after_id` の昇順で最大200件を取得する。本文を含む応答には約512 KiBの上限を設け、続きがある場合は `next_after_id` を返す。旧クライアント向けの `success` と `replies` は維持する。カーソル不正時は400を返す。
- HTTP は処理中の件数と全体の処理頻度を用途別に制限する。上限時は503と Retry-After を返す。既存の IP、ユーザー、投稿内容の保護は引き続き有効。
- チャット一覧の未読件数は会話ごとに100件で集計を止める。画面の99+表示に対応する。
- WS は既存の接続単位の保護に加えて全体の接続数と受信頻度を制限する。送信は接続ごとの有界キューを使い、滞留や送信タイムアウト時に切断する。ゲーム観戦チャットも同じ方式を使う。
- SQLite は既定で読み取り2接続、書き込み1接続を使う。読み取りプールと書き込みロックには待機時間と待機数の上限がある。共通クエリと稼働中の書き込みロック区間には SQLite の progress handler を設ける。SQLite VM の実行を中断し、未完了トランザクションをロールバックする。Python処理やOSのI/O待ちはこの期限で中断できない。
- CPU、メモリ、DB期限超過、WS送信待ちを定期的に確認する。継続した高負荷時は処理中の上限と新規WS接続枠を縮小する。管理者向け `/api/admin/server_stats` の `load_control` に計測値を含める。

## 設定

| 環境変数 | 既定値 | 用途 |
| --- | --- | --- |
| SQLITE_READERS | 2 | 読み取り接続数。0〜4 |
| DB_WAIT_SECONDS | 0.75 | DB枠の待機上限 |
| DB_MAX_WAITERS | 64 | DB枠ごとの待機数上限 |
| DB_QUERY_SECONDS | 1.5 | 共通クエリの実行期限 |
| DB_TRANSACTION_SECONDS | 5.0 | 稼働中の書き込みロック区間の期限 |
| WS_TOTAL_LIMIT | 600 | WSの全体接続上限 |

用途別の処理予算は `load_control.py` の `POLICIES` にある。値は初期設定であり、実環境での応答時間、503率、CPU、DB待機、WSキューを見て調整する。既存DBのインデックス作成には時間と空き容量が必要になるため、バックアップを取得してから初回起動を行う。

## 起動とプロキシ

アプリを直接起動する場合は `python app.py` を使用する。外部の Uvicorn 起動設定を使う場合も、1 worker と WSフレーム上限を設定する。

```sh
uvicorn app:app --host 127.0.0.1 --port 8080 --workers 1 \
  --ws-max-size 4096 --ws-max-queue 4 --no-ws-per-message-deflate \
  --proxy-headers --forwarded-allow-ips 127.0.0.1
```

nginx からの接続だけを許可し、Cloudflare のクライアントIPヘッダーは信頼できる cloudflared 経路からのみ採用する。nginx の本文サイズ、接続タイムアウト、WS Upgrade 設定も確認する。公開経路の帯域や接続枯渇には Cloudflare と nginx 側の制限も必要になる。

## 検証

```sh
python -m unittest discover -s tests -v
node --test tests/reply_sync.test.cjs
```

テストは一時SQLiteを使用する。実運用データでの負荷試験はステージング環境で行い、通常時と高負荷時の p95、503率、DB待機時間、RSS、WS切断率を確認する。

## 本番適用と切り戻し

1. 対象のPythonバージョン、依存パッケージ、起動コマンドを確認する。SQLiteファイルの実際のパスと空き容量を確認する。
2. SQLiteのバックアップAPIで稼働中の整合したバックアップを取得する。例として、管理者だけが読める保存先を用意し、`sqlite3 "$SQLITE_DB_PATH" ".backup '/secure/backup/talk-ch-before.db'"` を実行する。バックアップに対して `PRAGMA integrity_check;` を実行し、復元手順もステージングで確認する。DBがWALモードの場合、稼働中のDB本体だけをコピーしない。
3. ステージングでバックアップから復元したDBを使い、起動時の索引作成、ログイン、投稿、DM、ゲーム、WS再接続を確認する。実データを扱う場合はアクセスを制限する。
4. 1 worker とWSフレーム上限を確認してデプロイする。Cloudflare/nginxの経路とヘッダー設定を確認し、短時間のスモークテストを行う。
5. 管理画面の `load_control`、503率、DB待機、WALサイズ、WS切断率を監視する。閾値は実測に合わせて調整する。
6. 問題があればまずアプリを前のバージョンへ戻す。DB復元が必要な場合は全書き込みを停止し、障害時DBを保全してから復元する。バックアップ取得後の更新は復元で失われるため、差分を確認してから実施する。

## WS・HTTP・DB の公平性

- WS の受信は既存の接続単位制限を通過した後、会員IDまたは端末単位の予算を確認する。ping とゲーム等のメッセージは別の全体予算を使用する。
- スレッド・ゲームのログイン済み会員は会員ID単位で接続を数える。ゲストの端末・IP上限とプロセス全体の上限は維持する。
- HTTP は用途別の全体予算に加え、端末単位の予算を先に確認する。cookie のない接続には共有IPを考慮した枠を使う。cookie の形式は認証の証明として扱わない。
- 読み取りプールは同一会員・端末の同時実行を1件に抑える。DB枠待機には既存の `DB_WAIT_SECONDS` と `DB_MAX_WAITERS` を適用する。複数の識別子を使うアクセスには全体上限も必要になる。

調整可能な環境変数は `WS_PER_TOKEN`、`WS_PER_MEMBER`、`WS_PER_IP`、`WS_PER_ANON_IP`、`WS_THREAD_GAME_TOTAL`、`WS_MESSAGE_RATE`、`WS_MESSAGE_BURST`、`WS_PING_RATE`、`WS_PING_BURST`、`WS_ID_RATE`、`WS_ID_BURST`、`WS_ID_MAX`、`HTTP_ID_SCALE`、`HTTP_ID_MAX`。初期値から変更する場合は、拒否数、DB待機、WSキューと正常利用の応答を確認する。
